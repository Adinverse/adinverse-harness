"""One harness job: worktree, baseline, decompose, chunks in order, final check, report."""
import json
import os
import posixpath
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from . import adin, chunks as chunks_mod, paths, plan as plan_mod, record, report, workspace
from .chunks import RUN_KINDS, BadDecomposition, Chunk

EXIT_CODES = {"green": 0, "red": 1, "server_down": 2, "ask": 3, "env_broken": 4, "busy": 5,
              "interrupted": 130}
INFRA = {2: "server_down", 5: "busy"}
CHECK_TIMEOUT_S = 600
RETRY_HEADER = "\n\n# Your previous decomposition was unusable\n"
FAILED_HEADER = "\n\n# Previous attempt failed\n"
BACKOFF_S = (30, 60, 120, 240)  # then 240 for every later retry
SPLIT_MAX_CHUNKS = 4
# the first line of an adin report that stopped because the chunk's files do not fit one context
# (adinverse_agent.agent.THRASH_NOTE)
THRASH_NOTE = "context thrash"


@dataclass
class JobConfig:
    task: str
    check: str
    cwd: Path
    brief: str = ""
    submitter: str = "claude"
    wait_s: int = 1800
    timeout_s: int = 7200
    max_chunks: int = 12
    plan_file: str = ""  # superpowers plan: chunks come from it, not from adin's decompose
    spec: bool = False  # --spec: each plan task gets a read-only spec step (rules, conventions, patterns) first


@dataclass
class JobResult:
    job_id: str
    outcome: str
    exit_code: int
    chunks: list[Chunk] = field(default_factory=list)
    branch: str = ""
    worktree: str = ""
    diff_path: str = ""
    question: str | None = None
    note: str = ""
    seconds: float = 0.0
    check: str = ""  # the job's final check (the report names it when only it is left)
    review: dict | None = None  # review loop of a plan job (rounds, open findings): never fails a job
    decisions: list[dict] = field(default_factory=list)  # choices planning took without asking: {decision, basis, from, chunk}
    questions: list[str] = field(default_factory=list)  # planning questions nobody answered


class NoSuchJob(Exception):
    """resume_job was given an id with no state.json."""


def run_check(cmd: str, cwd: Path) -> tuple[int | None, str]:
    """(exit code, output); exit None means it timed out (counts as red)."""
    try:
        r = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                           timeout=CHECK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, f"timed out after {CHECK_TIMEOUT_S}s"
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _first_word(cmd: str) -> str:
    """The check's program name, skipping leading VAR=value assignments."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        words = cmd.split()
    for w in words:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
            return w
    return ""


def env_broken(rc: int | None, output: str, cmd: str) -> bool:
    """The check could not start (126/127, or the shell says its program is not found).

    Deliberately narrow: a TDD-red baseline often fails with ModuleNotFoundError or
    "No such file or directory", which is the task, not a broken environment.
    """
    if rc in (126, 127):
        return True
    if rc in (0, None):
        return False
    word = _first_word(cmd)
    if not word:
        return False
    return any("not found" in line and word in line for line in output.splitlines())


def workspace_from_state(job_id: str, st: dict) -> workspace.Workspace:
    w = st["workspace"]
    return workspace.Workspace(
        source=Path(w["source"]), path=Path(w["path"]), branch=w["branch"], base=w["base"],
        subdir=w["subdir"],
        excluded=workspace.read_excluded(job_id) or list(w.get("excluded", [])))


class _TimedOut(Exception):
    """The job's timeout_s deadline passed before an adin call."""


class _Stop(Exception):
    """adin's answer ends the job here with `outcome` (the chunk goes back to pending)."""

    def __init__(self, outcome: str, note: str):
        super().__init__(note)
        self.outcome, self.note = outcome, note


def _adin_stop(job: "_Job", res: adin.AdinResult, unrestored=None) -> None:
    """adin exit 130 (interrupted) and 4 (bad args / environment) stop the job; neither is a red try."""
    if res.exit_code == 130:
        note = f"adin was interrupted; worktree left at {job.ws.path}"
        if unrestored:
            note += f"; adin left files not restored: {_files(unrestored)}"
        raise _Stop("interrupted", note)
    if res.exit_code == 4:
        msg = res.data.get("message") or res.data.get("note") or res.stderr_tail
        raise _Stop("env_broken", f"adin exited 4: {msg}")


def _files(paths_: list[str], n: int = 10) -> str:
    more = f" (+{len(paths_) - n} more)" if len(paths_) > n else ""
    return ", ".join(paths_[:n]) + more


class _Job:
    def __init__(self, cfg: JobConfig, job_id: str, ws: workspace.Workspace, clock, sleep):
        self.cfg, self.job_id, self.ws = cfg, job_id, ws
        self.clock, self.sleep = clock, sleep
        self.start = clock()
        self.deadline = self.start + cfg.timeout_s
        self.dir = paths.job_dir(job_id)
        self.chunks: list[Chunk] = []
        self.parents: list[Chunk] = []  # split chunks, replaced in self.chunks by their children
        self.index = 0  # first unfinished chunk
        self.infra_retries = 0  # infra retries of the decompose call (chunks record their own)
        self.status = "running"
        self.last_run_id: str | None = None
        self.last_commit: str | None = None
        self.question: str | None = None
        # an answer given to resume, kept until its `adin run --resume` is recorded
        self.pending_answer: dict | None = None  # {"run_id", "answer"}
        self.pid = os.getpid()  # the process running the job (saved; resume checks it)
        self.saved_pid: int | None = None  # pid found in state.json by load()
        self.baseline = ""
        # untracked files the job's own final check created: tolerated, never committed
        self.check_artifacts: list[str] = []
        self.review: dict | None = None
        self.plan_paths: dict[str, str] = {}
        self.specs: dict[str, str] = {}  # top-level chunk n -> its spec file (--spec)
        self.decisions: list[dict] = []  # from each chunk's plan: the user reads them in the report
        self.plan_questions: list[str] = []
        # split parent n -> questions its earlier parts asked (answered "a later part finishes it"); the last part
        # gets them in its brief
        self.part_questions: dict[str, list[str]] = {}
        self.brief_file: Path | None = None
        if cfg.brief.strip():
            self.brief_file = self.dir / "brief.md"
            self.brief_file.write_text(cfg.brief)

    def timeout(self) -> int:
        return max(60, int(self.deadline - self.clock()))

    def save_state(self) -> None:
        record.save_state(self.job_id, {
            "job_id": self.job_id, "cfg": record.cfg_dict(self.cfg),
            "workspace": record.workspace_dict(self.ws),
            "chunks": [c.to_dict() for c in self.chunks], "index": self.index,
            "parents": [c.to_dict() for c in self.parents],
            "infra_retries": self.infra_retries,
            "status": self.status, "last_run_id": self.last_run_id,
            "last_commit": self.last_commit, "baseline": self.baseline,
            "question": self.question, "plan_paths": self.plan_paths,
            "pending_answer": self.pending_answer, "pid": self.pid,
            "check_artifacts": self.check_artifacts, "part_questions": self.part_questions,
            "decisions": self.decisions, "plan_questions": self.plan_questions, "specs": self.specs,
        })

    @classmethod
    def load(cls, job_id: str, clock, sleep) -> "_Job":
        """Rebuild a job from its state.json (deadline restarts from now)."""
        try:
            st = record.load_state(job_id)
        except FileNotFoundError:
            raise NoSuchJob(f"no job {job_id}") from None
        cfg = JobConfig(**{**st["cfg"], "cwd": Path(st["cfg"]["cwd"])})
        ws = workspace_from_state(job_id, st)
        job = cls(cfg, job_id, ws, clock, sleep)
        job.chunks = [Chunk.from_dict(d) for d in st["chunks"]]
        job.parents = [Chunk.from_dict(d) for d in st.get("parents", [])]
        job.index = st["index"]
        job.infra_retries = st.get("infra_retries", 0)
        job.status = st["status"]
        job.last_run_id, job.last_commit = st.get("last_run_id"), st.get("last_commit")
        job.baseline = st.get("baseline", "")
        job.question = st.get("question")
        job.plan_paths = dict(st.get("plan_paths") or {})
        job.pending_answer = st.get("pending_answer")
        job.saved_pid = st.get("pid")
        job.check_artifacts = list(st.get("check_artifacts") or [])
        job.part_questions = {k: list(v) for k, v in (st.get("part_questions") or {}).items()}
        job.decisions = list(st.get("decisions") or [])
        job.specs = dict(st.get("specs") or {})
        job.plan_questions = list(st.get("plan_questions") or [])
        return job

    def chunk_row(self, chunk: Chunk) -> None:
        record.append_dataset({
            "kind": "chunk", "job_id": self.job_id, "n": chunk.n, "goal": chunk.goal,
            "check": chunk.check, "needs_thinking": chunk.needs_thinking,
            "outcome": chunk.status, "attempts": chunk.attempts,
            "plan_path": self.plan_paths.get(chunk.n),
            "run_ids": [a.get("run_id") for a in chunk.runs()],
        })

    def result(self, outcome: str, note: str = "", exit_code: int | None = None) -> JobResult:
        """A JobResult for the job as it stands; records nothing (finish() does)."""
        return JobResult(
            job_id=self.job_id, outcome=outcome,
            exit_code=EXIT_CODES[outcome] if exit_code is None else exit_code,
            chunks=self.chunks, branch=self.ws.branch, worktree=str(self.ws.path),
            diff_path=str(self.dir / "diff"), question=self.question, note=note,
            seconds=self.clock() - self.start, check=self.cfg.check, review=self.review,
            decisions=list(self.decisions), questions=list(self.plan_questions),
        )

    def refuse(self, note: str) -> JobResult:
        """Exit 4 for a resume that cannot go on; the job and its files stay as they were."""
        return self.result(self.status, note, exit_code=4)

    def finish(self, outcome: str, note: str = "") -> JobResult:
        self.status = outcome
        (self.dir / "diff").write_text(self.ws.diff(self.check_artifacts))
        res = self.result(outcome, note)
        self.save_state()
        record.save_final(self.job_id, res)
        record.append_dataset({
            "kind": "job", "job_id": self.job_id, "task": self.cfg.task, "check": self.cfg.check,
            "submitter": self.cfg.submitter, "repo": str(self.ws.source), "outcome": outcome,
            "chunks": len(self.chunks), "infra_retries": self.infra_retries,
            "green_chunks": sum(c.status == "green" for c in self.chunks),
            "seconds": round(res.seconds, 1),
        })
        return res


def _protected(job: _Job) -> list[str]:
    """`protect` of .adin/harness.json: paths no adin run may edit."""
    p = plan_mod.load_config(job.ws.source).get("protect")
    return [str(x) for x in p] if isinstance(p, list) else []


def _run_extras(job: _Job) -> dict:
    """Options from harness.json that every `adin run` gets: `protect` and `steps`."""
    out: dict = {}
    if prot := _protected(job):
        out["protect"] = prot
    steps = plan_mod.load_config(job.ws.source).get("steps")
    if isinstance(steps, int) and not isinstance(steps, bool) and steps > 0:
        out["steps"] = steps
    return out


STEPS_FREE_UNITS = 2   # a chunk touching this many files and test files runs on the base step budget
STEPS_PER_UNIT = 10    # each file or test file beyond that adds this many steps
STEPS_MAX_X = 2        # never more than this many times the base budget


def _test_paths(check: str) -> set[str]:
    return set(re.findall(r"[\w./-]+\.(?:test|spec)\.\w+", check or ""))


def chunk_steps(base: int, chunk: Chunk) -> int:
    """The step budget for one chunk's run, scaled with its size: the files it changes plus its
    test files (tests, or the test paths in its check), so a big feature chunk is not held to a small one's budget."""
    units = len(set(chunk.files) | (set(chunk.tests) or _test_paths(chunk.check)))  # allow adds only barrels
    return min(base + STEPS_PER_UNIT * max(0, units - STEPS_FREE_UNITS), base * STEPS_MAX_X)


def _call(job: _Job, fn, *args, chunk: Chunk | None = None, **kw) -> adin.AdinResult:
    """Every adin call goes through here: job deadline, then infra retries with backoff.

    Exit 2 / 5 sleeps 30, 60, 120, 240, 240, ... and retries the same call, stopping (and
    returning the last infra result) when the next sleep would take the total past
    cfg.wait_s. Each infra result is recorded on the chunk's attempts (`slept` 0 for the
    one it stopped on), or counted in job.infra_retries for the job-level decompose call.
    """
    waited, i = 0, 0
    while True:
        if job.clock() > job.deadline:
            raise _TimedOut
        if fn is adin.run:
            extras = _run_extras(job)
            if chunk is not None and "steps" in extras:
                extras["steps"] = chunk_steps(extras["steps"], chunk)
            kw = {**extras, **kw}
        res = fn(*args, timeout_s=job.timeout(), **kw)
        if res.exit_code not in INFRA:
            return res
        delay = BACKOFF_S[min(i, len(BACKOFF_S) - 1)]
        retry = waited + delay <= job.cfg.wait_s
        if chunk is not None:
            chunk.attempts.append({"kind": "infra", "exit_code": res.exit_code,
                                   "slept": delay if retry else 0})
        elif retry:
            job.infra_retries += 1
        job.save_state()
        if not retry:
            return res
        job.sleep(delay)
        waited += delay
        i += 1


def _decompose(job: _Job) -> str | None:
    """Fill job.chunks; return an infra outcome if adin is unavailable, else None."""
    cfg = job.cfg
    if cfg.plan_file:
        tasks = plan_mod.parse(Path(cfg.plan_file).read_text())
        job.chunks = plan_mod.build_chunks(tasks, cfg.check, plan_mod.load_config(job.ws.source))
        record.save_decompose(job.job_id, [{"plan": cfg.plan_file, "tasks": [t.to_dict() for t in tasks]}],
                              job.chunks)
        return None
    log: list[dict] = []
    brief_file = job.brief_file
    for attempt in (1, 2):
        res = _call(job, adin.plan, cfg.task, job.ws.cwd, check=cfg.check, brief_file=brief_file,
                    decompose=True, max_chunks=cfg.max_chunks, label=f"{job.job_id}/decompose")
        log.append({"attempt": attempt, "exit_code": res.exit_code, "data": res.data})
        if res.exit_code in (4, 130):
            record.save_decompose(job.job_id, log, [])
            _adin_stop(job, res)
        if res.exit_code in INFRA:
            record.save_decompose(job.job_id, log, [])
            return INFRA[res.exit_code]
        if not res.ok:
            reason = (f"adin plan exited {res.exit_code}: "
                      f"{res.data.get('note') or res.data.get('message') or res.stderr_tail}")
        else:
            raw = res.data.get("chunks")
            try:
                job.chunks = chunks_mod.validate(raw if isinstance(raw, list) else [], cfg.check,
                                                 max_chunks=cfg.max_chunks)
                break
            except BadDecomposition as e:
                reason = str(e)
        brief_file = job.dir / "brief-retry.md"
        brief_file.write_text(cfg.brief + RETRY_HEADER + reason + "\n")
    else:
        job.chunks = chunks_mod.whole_task(cfg.task, cfg.check)
        log.append({"fallback": "whole_task"})
    record.save_decompose(job.job_id, log, job.chunks)
    return None


def _existing(job: _Job, rels: list[str]) -> list[str]:
    return [r for r in rels if (job.ws.cwd / r).exists()]


def _known_red(chunk: Chunk) -> bool:
    """The chunk's check is red on the tree the next run starts from: test-first saw its test fail (and
    committed nothing after), every earlier run of this chunk ended red and restored its files, and the
    chunk check contains that test command."""
    failing = any(a.get("kind") == "test_first" and a.get("outcome") == "failing" for a in chunk.attempts)
    return bool(failing and chunk.test_check and chunk.test_check in chunk.check
                and all(r.get("outcome") != "green" for r in chunk.runs()))


def _red_out(chunk: Chunk) -> Path | None:
    """The saved output of the failing run `_known_red` relies on, when it is still on disk."""
    for a in reversed(chunk.attempts):
        if a.get("kind") == "test_first" and a.get("outcome") == "failing":
            out = Path(a["out"]) if a.get("out") else None
            return out if out is not None and out.is_file() else None
    return None


def _save_red(path: Path, rc: int | None, out: str) -> str:
    """Keep a failing check's output for the agent run that skips its own baseline; "" when it passed."""
    if rc in (0, None):
        return ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(out)
    except OSError:
        return ""
    return str(path)


PART_QUESTIONS_HEADER = "\n\n# Questions earlier parts of this task left open\n"


SPEC_STEPS = 12  # the spec step looks up rules, conventions and patterns before it plans: more than a replan's 8
SPEC_HEADER = "\n\n# Spec (written before any code, from the rules, conventions and patterns of this repo)\n"


def _spec_of(job: _Job, chunk: Chunk) -> str:
    """The spec text of the chunk's top-level task ("" without one)."""
    p = job.specs.get(chunk.n.split(".", 1)[0])
    try:
        return Path(p).read_text().strip() if p else ""
    except OSError:
        return ""


def _spec(job: _Job, chunk: Chunk) -> str | None:
    """--spec, once per top-level plan task: `adin plan` with more steps; it settles open points by rule,
    then convention, then pattern, and its decisions reach the report. Returns an infra outcome or None."""
    if not job.cfg.spec or not chunk.kind or _is_child(chunk) or any(a.get("kind") == "spec" for a in chunk.attempts):
        return None
    p, infra = _think(job, chunk, _chunk_brief(job, chunk), "spec", "spec.md", steps=SPEC_STEPS)
    if infra:
        return infra
    chunk.attempts.append({"kind": "spec", "outcome": "planned" if p else "no_plan"})
    if p:
        job.specs[chunk.n] = str(p)
    job.save_state()
    return None


def _chunk_brief(job: _Job, chunk: Chunk) -> Path | None:
    """The job brief, plus the plan task's own text for a plan chunk, plus its spec (--spec), plus, for the last part
    of a split, the questions its earlier parts asked (otherwise the last part may guess the right change while the
    answer was dropped)."""
    asked = [] if chunk.may_skip or not _is_child(chunk) else job.part_questions.get(chunk.n.rsplit(".", 1)[0], [])
    spec = _spec_of(job, chunk)
    if not chunk.body and not asked and not spec:
        return job.brief_file
    text = job.cfg.brief
    if chunk.body:
        text += "\n\n# Plan task\n" + chunk.body + "\n"
    if spec:
        text += SPEC_HEADER + spec + "\n"
    if asked:
        text += PART_QUESTIONS_HEADER + "".join(f"- {q}\n" for q in asked)
    p = record.chunk_dir(job.job_id, chunk.n) / "brief.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


TEST_FIRST_TRIES = 2


def _test_first(job: _Job, chunk: Chunk) -> str | None:
    """Plan chunks: `adin run --kind add-test` until the task's test exists and fails.

    The harness inverts the check: the step is green when adin exits 0 and the scoped
    test then FAILS. Returns None to go on to the code run (also when the task has no test
    file: skipped, said on the chunk), an infra outcome, or "red" when two tries gave no
    failing test (the chunk is gave_up: the job stops, Claude fixes by hand). A question from
    adin here counts as a red try.
    """
    if not chunk.kind or any(a.get("kind") == "test_first" and a.get("outcome") in ("failing", "skipped")
                             for a in chunk.attempts):
        return None
    if not chunk.tests:
        chunk.attempts.append({"kind": "test_first", "outcome": "skipped",
                               "why": "no test file in the plan task"})
        job.save_state()
        return None
    if all((job.ws.cwd / t).is_file() for t in chunk.tests):
        if chunk.test_check == job.cfg.check and job.baseline == "red" and job.ws.head() == job.ws.base:
            # the job's baseline just ran this very check on this very tree: no second run
            chunk.attempts.append({"kind": "test_first", "outcome": "failing",
                                   "why": "the test already exists and fails (job baseline)",
                                   "out": str(job.dir / "baseline.out")})
            job.save_state()
            return None
        rc, out = run_check(chunk.test_check, job.ws.cwd)
        if rc not in (0, None) and not env_broken(rc, out, chunk.test_check):
            chunk.attempts.append({"kind": "test_first", "outcome": "failing",
                                   "why": "the test already exists and fails",
                                   "out": _save_red(job.dir / f"red-{chunk.n}.out", rc, out)})
            job.save_state()
            return None
    goal = f"write the failing test for: {chunk.goal}"
    for _ in range(TEST_FIRST_TRIES):
        k = sum(a.get("kind") == "test_first" and a.get("outcome") == "red" for a in chunk.attempts) + 1
        if k > TEST_FIRST_TRIES:
            break
        res = _call(job, adin.run, goal, chunk.test_check, job.ws.cwd, chunk=chunk,
                    brief_file=_chunk_brief(job, chunk), label=f"{job.job_id}/{chunk.n}/test",
                    kind="add-test", allow=chunk.tests, hints=_existing(job, chunk.tests))
        if res.exit_code in INFRA:
            chunk.status = "pending"
            job.save_state()
            return INFRA[res.exit_code]
        record.save_test_first(job.job_id, chunk, k, res)
        entry = {"kind": "test_first", "k": k, "run_id": res.data.get("run_id"),
                 "exit_code": res.exit_code}
        chunk.attempts.append(entry)
        if res.data.get("run_id"):
            job.last_run_id = res.data["run_id"]
        unrestored = res.data.get("unrestored")
        if res.exit_code in (4, 130):
            entry["outcome"] = "stopped"
            job.save_state()
            _adin_stop(job, res, unrestored if isinstance(unrestored, list) else None)
        if res.ok:
            rc, out = run_check(chunk.test_check, job.ws.cwd)
            if rc == 0:
                entry.update(outcome="red", why="the test already passes")
            elif env_broken(rc, out, chunk.test_check):
                entry.update(outcome="red", why=f"the test command could not run (exit {rc})")
            else:
                entry["outcome"] = "failing"
                entry["out"] = _save_red(job.dir / f"red-{chunk.n}.out", rc, out)
                entry["commit"] = job.ws.commit(f"harness {chunk.n} test: {chunk.goal[:50]}",
                                                job.check_artifacts)
                if entry["commit"]:
                    job.last_commit = job.ws.head()
                job.save_state()
                return None
        else:
            entry.update(outcome="red", why=f"adin exited {res.exit_code}"
                                            f" ({res.data.get('outcome')})")
        job.save_state()
    chunk.status = "gave_up"
    job.save_state()
    job.chunk_row(chunk)
    return "red"


def _attempt(job: _Job, chunk: Chunk, plan_file: Path | None,
             kind: str = "execute", answer: str | None = None) -> adin.AdinResult:
    """One `adin run` of the chunk (after any infra retries), recorded as chunks/<n>/attempts/<k>.json.

    With `answer`, it is `adin run --resume <asked run> --answer ...` instead (same rung,
    run id from job.pending_answer, which is cleared once the resumed run is recorded).
    An infra result that outlasted the wait is already on chunk.attempts as kind "infra".
    """
    label = f"{job.job_id}/{chunk.n}"
    if answer is None:
        extra = {}
        if chunk.kind:
            # tests and source files open from the start (the agent preloads its hints)
            extra = {"kind": chunk.kind, "allow": chunk.allow,
                     "hints": _existing(job, list(dict.fromkeys(chunk.tests + chunk.files))),
                     "baseline_red": _known_red(chunk), "baseline_out": _red_out(chunk), "may_skip": chunk.may_skip}
        res = _call(job, adin.run, chunk.goal, chunk.check, job.ws.cwd, chunk=chunk,
                    brief_file=_chunk_brief(job, chunk), plan_file=plan_file, label=label, **extra)
    else:
        res = _call(job, adin.resume, job.pending_answer["run_id"], answer, job.ws.cwd,
                    chunk=chunk, label=label)
    if res.exit_code in INFRA:
        return res
    k = len(chunk.runs()) + 1
    record.save_attempt(job.job_id, chunk, k, res)
    q = res.data.get("question")
    if chunk.may_skip and _is_child(chunk) and res.exit_code != 3 and isinstance(q, str) and q.strip():
        job.part_questions.setdefault(chunk.n.rsplit(".", 1)[0], []).append(f"part {chunk.n}: {q.strip()}")
    entry = {
        "k": k, "kind": kind, "run_id": res.data.get("run_id"), "exit_code": res.exit_code,
        "outcome": res.data.get("outcome"), "plan_file": str(plan_file) if plan_file else None,
    }
    if answer is not None:
        entry.update(resumed=True, answer=answer)
        if res.exit_code != 130:  # an interrupted answered run is retried with the same answer
            job.pending_answer = None
    unrestored = res.data.get("unrestored")
    if isinstance(unrestored, list) and unrestored:
        entry["unrestored"] = [str(u) for u in unrestored]
    chunk.attempts.append(entry)
    if res.data.get("run_id"):
        job.last_run_id = res.data["run_id"]
    if res.exit_code in (4, 130):
        job.save_state()
        _adin_stop(job, res, entry.get("unrestored"))
    if entry.get("unrestored"):
        job.save_state()
        raise _Stop("red", f"adin could not restore {_files(entry['unrestored'])} in "
                           f"{job.ws.path}: commit or discard them, then resume")
    return res


def _think(job: _Job, chunk: Chunk, brief_file: Path | None = None, stage: str = "plan",
           name: str = "plan.md", steps: int = 8) -> tuple[Path | None, str | None]:
    """`adin plan` for the chunk → (plan file or None, infra outcome or None)."""
    res = _call(job, adin.plan, chunk.goal, job.ws.cwd, chunk=chunk, check=chunk.check,
                brief_file=brief_file or job.brief_file, label=f"{job.job_id}/{chunk.n}/{stage}", steps=steps)
    _adin_stop(job, res)
    if res.exit_code in INFRA:
        return None, INFRA[res.exit_code]
    text = res.data.get("plan")
    if not res.ok or not isinstance(text, str) or not text.strip():
        return None, None
    p = record.save_plan(job.job_id, chunk.n, text, name)
    job.plan_paths[chunk.n] = str(p)
    _keep_decisions(job, chunk, res.data)
    return p, None


def _keep_decisions(job: _Job, chunk: Chunk, data: dict) -> None:
    """The plan's own choices (rule, convention or pattern) and open questions, once each, for the report."""
    for d in data.get("decisions") or []:
        if isinstance(d, dict) and d.get("decision"):
            row = {**{k: str(d.get(k, "")) for k in ("decision", "basis", "from")}, "chunk": chunk.n}
            if not any(r["decision"] == row["decision"] for r in job.decisions):
                job.decisions.append(row)
    for q in data.get("questions") or []:
        if isinstance(q, str) and q.strip() and q not in job.plan_questions:
            job.plan_questions.append(q.strip())


def _failure_brief(job: _Job, chunk: Chunk, data: dict, name: str) -> Path:
    """Job brief plus what the failed attempt reported (check digest, files touched)."""
    files = data.get("files")
    paths_touched = []
    for f in files if isinstance(files, list) else []:
        path = f.get("path") if isinstance(f, dict) else f
        if isinstance(path, str) and path:
            paths_touched.append(path)
    text = (job.cfg.brief + FAILED_HEADER + str(data.get("check_detail") or data.get("check") or "")
            + "\nFiles touched: " + ", ".join(paths_touched) + "\n")
    p = record.chunk_dir(job.job_id, chunk.n) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def _split(job: _Job, chunk: Chunk, brief_file: Path, by_files: bool = False) -> tuple[list[Chunk], str | None]:
    """`adin plan --decompose` on this chunk alone → (children, infra outcome or None).

    A plan chunk whose files do not fit one context (`by_files`), or whose decompose gives no parts, is split by
    its files instead: the decompose has to read the same files and runs out of context the same way.
    Fewer than 2 usable children means no split (empty list).
    """
    children: list[Chunk] = []
    data: dict = {"by_files": True}
    if not by_files:
        res = _call(job, adin.plan, chunk.goal, job.ws.cwd, chunk=chunk, check=chunk.check,
                    brief_file=brief_file, decompose=True, max_chunks=SPLIT_MAX_CHUNKS,
                    label=f"{job.job_id}/{chunk.n}/split")
        _adin_stop(job, res)
        if res.exit_code in INFRA:
            return [], INFRA[res.exit_code]
        raw = res.data.get("chunks")
        data = {"exit_code": res.exit_code, "data": res.data}
        if res.ok:
            try:
                children = chunks_mod.validate(raw if isinstance(raw, list) else [], chunk.check,
                                               prefix=f"{chunk.n}.", max_chunks=SPLIT_MAX_CHUNKS)
            except BadDecomposition:
                children = []
    if chunk.kind and len(children) < 2:
        children = plan_mod.split_by_files(chunk, plan_mod.load_config(job.ws.source), SPLIT_MAX_CHUNKS, job.ws.cwd)
        known = [a for a in chunk.attempts if a.get("kind") == "test_first" and a.get("outcome") == "failing"]
        for c in children:
            c.attempts = [dict(a) for a in known[-1:]]
        data["by_files"] = bool(children)
    elif chunk.kind:
        known = [a for a in chunk.attempts if a.get("kind") == "test_first" and a.get("outcome") == "failing"]
        for c in children:
            c.kind, c.allow, c.tests, c.layer, c.body = chunk.kind, list(chunk.allow), list(chunk.tests), \
                chunk.layer, chunk.body
            c.test_check, c.keep_green = chunk.test_check, True
            if c.check == chunk.check or not c.check:
                c.check = chunk.check
            c.attempts = [dict(a) for a in known[-1:]]  # the tests already exist and fail: no test-first again
    record.save_split(job.job_id, chunk.n, data, children)
    return (children if len(children) >= 2 else []), None


def _settle(job: _Job, chunk: Chunk, res: adin.AdinResult) -> str | None:
    """Outcome of a run that ends the chunk (green | ask | infra), or None when it was red."""
    if res.ok:
        sha = job.ws.commit(f"harness {chunk.n}: {chunk.goal[:60]}", job.check_artifacts)
        job.last_commit = job.ws.head()
        chunk.attempts[-1]["commit"] = sha
        chunk.status = "green"
        job.save_state()
        job.chunk_row(chunk)
        return "green"
    if res.exit_code in INFRA:
        chunk.status = "pending"
        job.save_state()
        return INFRA[res.exit_code]
    if res.exit_code == 3:
        chunk.status = "asked"
        job.question = res.data.get("question") or "(adin asked without a question)"
        job.save_state()
        return "ask"
    return None


def _is_child(chunk: Chunk) -> bool:
    return "." in chunk.n


# a plan chunk this big is split by its files before any run (48k context): every chunk that thrashed had 20+
# files and ~29k+ tokens of them, and none that went green on its own had 20 files
UPFRONT_SPLIT_FILES, UPFRONT_SPLIT_TOKENS = 20, 28000


def _too_big(job: _Job, chunk: Chunk) -> str | None:
    """Why the chunk's files cannot fit one context together, or None. Only a chunk the file split can cut."""
    files = list(dict.fromkeys(chunk.tests + chunk.files))
    if len(files) < UPFRONT_SPLIT_FILES or not plan_mod.split_by_files(chunk):
        return None
    tokens = 0
    for f in files:
        try:
            tokens += len((job.ws.cwd / f).read_text(errors="replace")) // 4
        except OSError:
            pass
    if tokens < UPFRONT_SPLIT_TOKENS:
        return None
    return f"too big for one context ({len(files)} files, ~{tokens // 1000}k tokens)"


def _splittable(chunk: Chunk, used: set[str]) -> bool:
    return "split" not in used and not _is_child(chunk)


def _used_rungs(chunk: Chunk) -> set[str]:
    """Ladder rungs this chunk already spent ("execute", "replan", "split").

    A run that asked (exit 3) has not spent its rung until the answered run comes back; nor has
    one that was interrupted (130) or could not start (4).
    """
    used = set()
    for a in chunk.attempts:
        if a.get("kind") == "rung":
            used.add(a["rung"])
        elif a.get("kind") in RUN_KINDS and a.get("exit_code") not in (3, 4, 130):
            used.add(a["kind"])
    return used


def _last_report(job: _Job, chunk: Chunk) -> dict:
    """The adin report of the chunk's last run, read back from its attempts/<k>.json."""
    runs = chunk.runs()
    if not runs:
        return {}
    p = record.chunk_dir(job.job_id, chunk.n) / "attempts" / f"{runs[-1]['k']}.json"
    try:
        data = json.loads(p.read_text()).get("report")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _run_chunk(job: _Job, chunk: Chunk, answer: str | None = None) -> str:
    """Run one chunk to an outcome: green | red | ask | server_down | busy | split.

    Red goes up the recovery ladder, each rung at most once: replan, split (top-level
    chunks only; depth 1), give up. "split" means job.chunks[job.index] is now the
    first child and the chunk itself moved to job.parents. Rungs already spent (on a
    resumed job) are skipped; `answer` first resumes the run that asked.
    """
    cfg = job.cfg
    chunk.status = "running"
    if not chunk.runs() and chunk.check != cfg.check and not chunk.keep_green:
        rc, _ = run_check(chunk.check, job.ws.cwd)
        if rc == 0:  # already green: it proves nothing, use the final check
            chunk.check = cfg.check
            chunk.check_replaced = True
    job.save_state()

    def pending(infra: str) -> str:
        chunk.status = "pending"
        job.save_state()
        return infra

    def run(plan_file: Path | None, kind: str, ans: str | None = None) -> tuple[str | None, dict]:
        res = _attempt(job, chunk, plan_file, kind, ans)
        job.save_state()
        return _settle(job, chunk, res), res.data

    data = _last_report(job, chunk)  # the last red run's report, for the replan / split briefs
    if answer is not None:
        asked = chunk.runs()[-1]
        plan = asked.get("plan_file")
        outcome, data = run(Path(plan) if plan else None, asked["kind"], answer)
        if outcome:
            return outcome
    used = _used_rungs(chunk)

    if answer is None and "execute" not in used:
        stop = _test_first(job, chunk)
        if stop:
            return stop
        infra = _spec(job, chunk)
        if infra:
            return pending(infra)

    big = None
    if answer is None and "execute" not in used and chunk.kind and _splittable(chunk, used):
        big = _too_big(job, chunk)
    if big:  # a first run that would thrash for minutes: split before it
        for rung in ("execute", "replan"):
            chunk.attempts.append({"kind": "rung", "rung": rung, "outcome": f"skipped: {big}"})
        job.save_state()
        used |= {"execute", "replan"}

    if "execute" not in used:
        plan_file = None
        if chunk.needs_thinking:
            plan_file, infra = _think(job, chunk)
            if infra:
                return pending(infra)
        outcome, data = run(plan_file, "execute")
        if outcome:
            return outcome

    # a. replan with the failure, then execute again; a run stopped on context thrash skips it: the chunk's files
    # do not fit one context, a new plan for the same chunk cannot change that, and the split rung can
    thrash = bool(big) or str(data.get("check", "")).startswith(THRASH_NOTE)
    if "replan" not in used and thrash and _splittable(chunk, used):
        chunk.attempts.append({"kind": "rung", "rung": "replan", "outcome": "skipped: context thrash"})
        job.save_state()
        used.add("replan")
    if "replan" not in used:
        brief = _failure_brief(job, chunk, data, "replan-brief.md")
        plan_file, infra = _think(job, chunk, brief, "replan", "replan-plan.md")
        if infra:
            return pending(infra)
        if plan_file is None:
            chunk.attempts.append({"kind": "rung", "rung": "replan", "outcome": "no_plan"})
            job.save_state()
        else:
            outcome, data = run(plan_file, "replan")
            if outcome:
                return outcome

    # b. split into 2-4 children, run in its place (children are never split again); a plan chunk's children
    # keep its kind, allow list and tests, so a task too big for one context still runs as smaller steps
    if _splittable(chunk, used):
        brief = _failure_brief(job, chunk, data, "split-brief.md")
        children, infra = _split(job, chunk, brief, by_files=thrash and bool(chunk.kind))
        if infra:
            return pending(infra)
        if children:
            chunk.status = "split"
            job.parents.append(chunk)
            job.chunks[job.index:job.index + 1] = children
            job.save_state()
            return "split"
        chunk.attempts.append({"kind": "rung", "rung": "split", "outcome": "no_split"})

    # c. give up: later chunks may depend on this one, so the job stops here
    chunk.status = "gave_up"
    job.save_state()
    job.chunk_row(chunk)
    return "red"


def _settle_parent(job: _Job, chunk: Chunk) -> None:
    """A split parent is green when its last child is, and gave_up when any child gives up."""
    if not _is_child(chunk):
        return
    parent_n = chunk.n.rsplit(".", 1)[0]
    parent = next((p for p in job.parents if p.n == parent_n), None)
    if parent is None or parent.status != "split":  # already settled (e.g. a child gave up)
        return
    if chunk.status == "gave_up":
        parent.status = "gave_up"
    elif chunk.status == "green":
        nxt = job.chunks[job.index + 1] if job.index + 1 < len(job.chunks) else None
        if nxt is not None and nxt.n.startswith(parent_n + "."):
            return
        parent.status = "green"
    else:
        return
    job.save_state()
    job.chunk_row(parent)


def _red_note(chunk: Chunk) -> str:
    runs = chunk.runs()
    if not runs:
        tf = [a for a in chunk.attempts if a.get("kind") == "test_first"]
        if tf:
            return f"chunk {chunk.n} gave up in test-first: {tf[-1].get('why')}"
    last = runs[-1] if runs else {}
    return f"chunk {chunk.n} gave up (adin exit {last.get('exit_code')}, {last.get('outcome')})"


def _run_from_index(job: _Job, answer: str | None = None) -> str:
    """Run job.chunks from job.index; index stays on the chunk that stopped the job.

    `answer` goes to the first chunk (the one that asked).
    """
    while job.index < len(job.chunks):
        chunk = job.chunks[job.index]
        outcome = _run_chunk(job, chunk, answer)
        answer = None
        if outcome == "split":
            continue
        _settle_parent(job, chunk)
        if outcome != "green":
            return outcome
        job.index += 1
    job.save_state()
    return "green"


def _stop_note(job: _Job, outcome: str) -> str:
    chunk = job.chunks[job.index]
    if outcome == "red":
        return _red_note(chunk)
    if chunk.n == "gap" or chunk.n.startswith("gap."):
        return "stopped at the gap chunk"
    return f"stopped at chunk {chunk.n}"


def _has_gap(job: _Job) -> bool:
    return any(c.n == "gap" or c.n.startswith("gap.") for c in job.chunks + job.parents)


def _final_check(job: _Job) -> tuple[int | None, list[str]]:
    """Run the final check → (rc, the worktree's dirt just before it).

    Untracked files the check itself creates (.coverage, junit.xml, build output) are
    recorded in job.check_artifacts: never committed, not counted as dirt or diff.
    """
    before = [p for p in job.ws.dirty() if p not in job.check_artifacts]
    rc, _ = run_check(job.cfg.check, job.ws.cwd)
    created = [p for p in job.ws.untracked() if p not in before]
    job.check_artifacts = sorted(set(job.check_artifacts) | set(created))
    job.save_state()
    return rc, before


def _covered_final(job: _Job) -> tuple[int, list[str]] | None:
    """(0, dirt) without a run when the job's only chunk just went green on a check that contains the
    final check, on the tree that is HEAD now (its run committed and nothing changed since); else None."""
    if len(job.chunks) != 1 or job.parents:
        return None
    c = job.chunks[0]
    runs = c.runs()
    if c.status != "green" or not runs or runs[-1].get("outcome") != "green" or job.cfg.check not in c.check:
        return None
    if not runs[-1].get("commit") or runs[-1]["commit"] != job.ws.head():
        return None
    dirty = [p for p in job.ws.dirty() if p not in job.check_artifacts]
    return None if dirty else (0, [])


def _branch_empty(job: _Job) -> bool:
    """The committed branch diff (base..HEAD) is empty."""
    return not job.ws.diff_range(job.ws.base).strip()


REVIEW_ROUNDS, REVIEW_ROUNDS_MAX = 3, 5
ROUTED_ROLES = ("conventions", "code")  # flow review is advisory: reported, never sent back
ABOUT_TESTS = re.compile(r"\b(untested|test coverage|(missing|no|weak|lacks?|insufficient) "
                         r"(unit )?(tests?|assertions?)|(unit )?tests? (is|are) (missing|weak))\b", re.I)
LESSON_CHARS = 160
_DIFF_FILE = re.compile(r"^\+\+\+ b/(.+)$", re.M)


def _review_rounds(job: _Job) -> int:
    """`review_rounds` of .adin/harness.json, clamped to 1..5 (default 3)."""
    n = plan_mod.load_config(job.ws.source).get("review_rounds")
    if isinstance(n, bool) or not isinstance(n, int):
        return REVIEW_ROUNDS
    return max(1, min(REVIEW_ROUNDS_MAX, n))


def _message(f: dict) -> str:
    return " ".join(str(f.get("message") or f.get("claim") or "").split())


def _key(f: dict) -> tuple:
    return f.get("file"), f.get("rule_id") or _message(f)


def _routable(f: dict) -> bool:
    return f.get("role") in ROUTED_ROLES and f.get("severity") == "important"


def _review_diff(job: _Job, rev: str, name: str) -> tuple[list[dict], int, str]:
    """Every reviewer over the diff rev..HEAD → (findings tagged with their role, reviewers that
    answered, why the others did not). A role that is off for the tier (exit 4) is skipped silently."""
    p = job.dir / f"review{name}.diff"
    p.write_text(job.ws.diff_range(rev))
    findings, answered, notes = [], 0, []
    for role in adin.REVIEW_ROLES:
        res = adin.review(p, job.ws.cwd, role)
        found = res.data.get("findings")
        if res.exit_code == 4:
            continue
        if res.ok and isinstance(found, list):
            answered += 1
            findings += [{**f, "role": role} for f in found if isinstance(f, dict)]
        else:
            why = res.data.get("message") or res.data.get("note") or res.stderr_tail or f"exit {res.exit_code}"
            notes.append(" ".join(str(why).split())[:200])
    return findings, answered, "; ".join(notes)


def _route(job: _Job, todo: list[dict]) -> dict[str, tuple[list[str], list[dict]]]:
    """Findings per executor: `unit-test` (a test file, or a finding about missing or weak tests)
    or `code`, each with the files that executor may touch."""
    groups: dict[str, tuple[list[str], list[dict]]] = {"code": ([], []), "unit-test": ([], [])}
    protected = set(_protected(job))
    for f in todo:
        file = str(f.get("file") or "")
        if plan_mod.is_test_file(file):
            kind, allow = "unit-test", [file]
        elif ABOUT_TESTS.search(_message(f)):
            tests = next((c.tests for c in job.chunks + job.parents if file in c.files and c.tests), None)
            tests = [t for t in tests or [] if t not in protected]
            kind = "unit-test"
            allow = list(tests or [f"{posixpath.dirname(file) or '.'}/__tests__/**"])
        else:
            kind, allow = "code", [file]
        f["executor"], f["allow"] = kind, allow
        allows, items = groups[kind]
        allows += [a for a in allow if a not in allows]
        items.append(f)
    return {k: v for k, v in groups.items() if v[1]}


def _touched(f: dict, files: set[str]) -> bool:
    """The round changed the finding's file, or a file its executor was allowed to edit."""
    return any(t == f.get("file") or any(fnmatchcase(t, a) for a in f.get("allow") or []) for t in files)


def _finding_line(f: dict) -> str:
    rule = f" [{f['rule_id']}]" if f.get("rule_id") else ""
    return f"{f.get('file')}:{f.get('line')}{rule} {_message(f)}"


def _round_brief(job: _Job, n: int, kind: str, items: list[dict], earlier: list[dict]) -> Path:
    """The job brief, this round's findings for the executor, and what happened to earlier rounds."""
    lines = [job.cfg.brief.rstrip(), "", f"# Review findings to fix (round {n})",
             *(f"- {_finding_line(f)}" for f in items)]
    if earlier:
        lines += ["", "# Earlier review rounds"]
        for r in earlier:
            lines.append(f"Round {r['n']} ({r['outcome']}):")
            lines += [f"- {_finding_line(f)} -> {f.get('fate', '?')}" for f in r["findings"]]
    p = job.dir / "review" / f"round-{n}-{kind}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n")
    return p


def _fix_round(job: _Job, n: int, todo: list[dict], rec: dict, earlier: list[dict]) -> bool:
    """One executor run per group, each committed; True when something was committed."""
    committed = False
    for kind, (allow, items) in _route(job, todo).items():
        rec["routed"][kind] = len(items)
        flag = "fix" if kind == "code" else "add-test"
        goal = ("address the review findings listed in the brief" if kind == "code"
                else "add or strengthen the tests the review findings ask for")
        res = _call(job, adin.run, goal, job.cfg.check, job.ws.cwd,
                    brief_file=_round_brief(job, n, kind, items, earlier),
                    label=f"{job.job_id}/review{n}/{kind}", kind=flag, allow=allow,
                    hints=_existing(job, allow) if kind == "unit-test" else None)
        if res.exit_code == 130:
            _adin_stop(job, res, res.data.get("unrestored"))
        if not res.ok:
            rec["outcome"] = "unavailable" if res.exit_code in INFRA else "red"
            if res.exit_code in INFRA or res.exit_code == 4:
                break
            continue
        if job.ws.commit(f"harness review {n}: {kind}", job.check_artifacts):
            committed = True
    return committed


def _lessons(fixed: list[dict]) -> list[str]:
    return [f"{f['rule_id']}: {_message(f)}"[:LESSON_CHARS] if f.get("rule_id") else _message(f)[:LESSON_CHARS]
            for f in fixed]


def _review_loop(job: _Job) -> dict:
    """Review the whole diff; send each important convention/code finding back to an executor,
    re-check and re-review, up to `review_rounds` times. Never fails the job: a round whose fix
    turns the final check red is rolled back and ends the loop with the findings open."""
    found, answered, note = _review_diff(job, job.ws.base, "")
    if not answered:
        return {"available": False, "findings": [], "note": note or "no reviewer is on for this tier",
                "rounds": [], "passed": False, "open": []}
    rounds: list[dict] = []
    protected = set(_protected(job))
    for n in range(1, _review_rounds(job) + 1):
        todo = [f for f in found if _routable(f) and f.get("file") not in protected]
        if not todo:
            break
        rec = {"n": n, "findings": todo, "routed": {"code": 0, "unit-test": 0}, "outcome": ""}
        rounds.append(rec)
        start = job.ws.head()
        try:
            committed = _fix_round(job, n, todo, rec, rounds[:-1])
            if committed:
                rc, _ = _final_check(job)
        except _TimedOut:
            job.ws.reset_to(start)
            rec["outcome"] = "timed_out"
            break
        if not committed:
            rec["outcome"] = rec["outcome"] or "no_change"
            for f in todo:
                f["fate"] = "not changed"
            break
        if rc != 0:
            job.ws.reset_to(start)
            rec["outcome"] = "rolled_back"
            for f in todo:
                f["fate"] = "rolled back"
            break
        fresh, answered, note = _review_diff(job, start, f"-{n}")
        if not answered:
            rec["outcome"] = "fixed, re-review unavailable"
            break
        touched = set(_DIFF_FILE.findall(job.ws.diff_range(start)))
        gone = {_key(f) for f in todo if _touched(f, touched)} - {_key(f) for f in fresh}
        fixed = [f for f in todo if _key(f) in gone]
        for f in todo:
            f["fate"] = ("fixed" if _key(f) in gone else "still open" if _touched(f, touched)
                         else "not changed")
        rec["outcome"] = "fixed" if fixed else "no_progress"
        lessons = _lessons(fixed)[:3]
        if lessons:
            adin.add_notes(lessons, job.cfg.cwd, job.job_id)
            rec["lessons"] = lessons
        seen = {_key(f) for f in fresh}
        found = fresh + [f for f in found if not _touched(f, touched) and _key(f) not in seen]
    open_ = [f for f in found if _routable(f) and f.get("file") not in protected]
    return {"available": True, "findings": found, "note": "", "rounds": rounds,
            "passed": not open_, "open": open_}


def _finish_checked(job: _Job, rc: int | None, dirty: list[str]) -> JobResult:
    """Finish on a final check the harness just ran (rc); `dirty` is the worktree's dirt
    just before it (from _final_check), so files the check itself wrote do not count."""
    if rc != 0:
        return job.finish("red", f"final check `{job.cfg.check}` still red after the gap "
                                 f"chunk (exit {rc})")
    if dirty:
        return job.finish("red", f"uncommitted changes in {job.ws.path} are not on the branch: "
                                 f"{_files(dirty)}")
    if _branch_empty(job):
        return job.finish("red", "no change: every chunk was green but the branch diff is empty")
    # the only green exit: a harness-run final check just passed, and the diff is non-empty
    if job.cfg.plan_file:
        job.review = _review_loop(job)
    return job.finish("green")


def _complete(job: _Job, answer: str | None = None) -> JobResult:
    """Chunks from job.index, then the gap chunk (once) while the final check is red."""
    outcome = _run_from_index(job, answer)
    if outcome != "green":
        return job.finish(outcome, _stop_note(job, outcome))
    rc, dirty = _covered_final(job) or _final_check(job)
    if rc != 0 and not _has_gap(job):
        gap = Chunk(n="gap", goal="Make the check pass: " + job.cfg.task, check=job.cfg.check,
                    needs_thinking=True, keep_green=False)
        job.chunks.append(gap)
        outcome = _run_from_index(job)
        if outcome != "green":
            return job.finish(outcome, _stop_note(job, outcome))
        # a split gap's children carry the model's own checks, so green children prove
        # nothing: re-run the final check
        rc, dirty = _final_check(job)
    return _finish_checked(job, rc, dirty)


def _body(job: _Job, answer: str | None = None) -> JobResult:
    """Whatever the job still lacks: provision + baseline, decomposition, then the chunks."""
    if not job.baseline:
        try:
            workspace.provision(job.ws)
        except workspace.EnvBroken as e:
            return job.finish("env_broken", str(e))
        before = job.ws.dirty()
        rc, out = run_check(job.cfg.check, job.ws.cwd)
        _save_red(job.dir / "baseline.out", rc, out)
        # the baseline is the final check too: what it writes is never committed either
        job.check_artifacts = sorted(set(job.check_artifacts)
                                     | {p for p in job.ws.untracked() if p not in before})
        if env_broken(rc, out, job.cfg.check):
            return job.finish("env_broken", f"baseline check `{job.cfg.check}` could not run "
                                            f"(exit {rc}): {out.strip()[-500:]}")
        job.baseline = "green" if rc == 0 else "red"
        job.save_state()
    if not job.chunks:
        infra = _decompose(job)
        if infra:
            return job.finish(infra, "adin unavailable during decomposition")
        job.save_state()
    return _complete(job, answer)


def _unrun(job: _Job) -> None:
    for c in job.chunks:
        if c.status == "running":
            c.status = "pending"


def _guarded(job: _Job, body) -> JobResult:
    """body() with the job timeout and Ctrl-C turned into a finished (recorded) job."""
    try:
        return body()
    except _TimedOut:
        _unrun(job)
        return job.finish("red", "job timed out")
    except _Stop as e:
        _unrun(job)
        return job.finish(e.outcome, e.note)
    except KeyboardInterrupt as e:
        _unrun(job)
        note = f"interrupted; worktree left at {job.ws.path}"
        if getattr(e, "unrestored", None):
            note += f"; adin left files not restored: {', '.join(e.unrestored)}"
        return job.finish("interrupted", note)


def run_job(cfg: JobConfig, *, sleep=time.sleep, clock=time.monotonic) -> JobResult:
    """Run a whole job. Raises workspace.NotARepo when cfg.cwd is not a git checkout."""
    job_id = paths.new_job_id()
    ws = workspace.create(Path(cfg.cwd), job_id)
    job = _Job(cfg, job_id, ws, clock, sleep)
    record.save_task(job_id, cfg, ws)
    job.save_state()
    return _guarded(job, lambda: _body(job))


def _hand_fix(job: _Job, chunk: Chunk | None) -> JobResult:
    """Claude's commits since the last harness commit fix `chunk` (None: the final check)."""
    since = job.last_commit or job.ws.base
    if not job.ws.commits_since(since):
        return job.refuse(f"commit your fix in {job.ws.path} first")
    check = chunk.check if chunk else job.cfg.check
    try:
        if chunk is None:
            rc, dirty = _final_check(job)
        else:
            rc, _ = run_check(check, job.ws.cwd)
            dirty = []
    except KeyboardInterrupt:  # nothing accepted yet: the job stays as it was
        return job.result("interrupted", "interrupted before your fix was checked; job unchanged")
    if rc != 0:
        return job.result("red", f"check `{check}` still red after your commits (exit {rc}); "
                                 "nothing recorded")
    if chunk is None and _branch_empty(job):
        return job.result("red", "no change: the branch diff is empty; nothing recorded")

    def accept() -> JobResult:
        record.append_dataset({
            "kind": "claude_fix", "job_id": job.job_id, "chunk": chunk.n if chunk else "final",
            "goal": chunk.goal if chunk else report.FINAL_GOAL + job.cfg.check,
            "diff": job.ws.diff_range(since),
        })
        job.last_commit = job.ws.head()
        if chunk is None:
            return _finish_checked(job, rc, dirty)
        chunk.status = "fixed_by_hand"
        job.index += 1
        job.status = "running"
        job.save_state()
        return _complete(job)

    return _guarded(job, accept)


def _final_by_hand(job: _Job, chunk: Chunk | None) -> JobResult | None:
    """Claude's commits since the last harness commit may finish the whole job: if the final
    check now passes on a non-empty diff, the job is green (one claude_fix row, every unfinished
    chunk fixed_by_hand). None when there are no such commits or the final check is red."""
    since = job.last_commit or job.ws.base
    if not job.ws.commits_since(since):
        return None
    try:
        rc, dirty = _final_check(job)
    except KeyboardInterrupt:
        return job.result("interrupted", "interrupted before your fix was checked; job unchanged")
    if rc != 0 or _branch_empty(job):
        return None
    gave_up = chunk if chunk is not None and chunk.status == "gave_up" else None

    def accept() -> JobResult:
        record.append_dataset({
            "kind": "claude_fix", "job_id": job.job_id, "chunk": gave_up.n if gave_up else "final",
            "goal": gave_up.goal if gave_up else report.FINAL_GOAL + job.cfg.check,
            "diff": job.ws.diff_range(since),
        })
        for c in job.chunks[job.index:] + job.parents:
            if c.status not in chunks_mod.DONE:
                c.status = "fixed_by_hand"
        job.index = len(job.chunks)
        job.last_commit = job.ws.head()
        job.question, job.pending_answer = None, None
        job.status = "running"
        job.save_state()
        return _finish_checked(job, rc, dirty)

    return _guarded(job, accept)


def _alive(pid) -> bool:
    """Another process with this pid exists (a job's runner that was not killed)."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def resume_job(job_id: str, answer: str | None = None, *, sleep=time.sleep,
               clock=time.monotonic) -> JobResult:
    """Continue a stopped job: after a question (`answer`), a hand fix, an interrupt or infra.

    Refusals come back with exit 4 and change nothing. Raises NoSuchJob for an unknown id.
    """
    job = _Job.load(job_id, clock, sleep)
    chunk = job.chunks[job.index] if job.index < len(job.chunks) else None
    if job.status == "ask":
        if not (answer or "").strip():
            return job.refuse("--answer is required")
        if not job.last_run_id:
            return job.refuse("nothing to resume (adin gave no run id to answer)")
    elif job.status == "running" and _alive(job.saved_pid):
        return job.refuse(f"job is still running (pid {job.saved_pid})")
    elif job.status not in ("red", "interrupted", "server_down", "busy", "running"):
        return job.refuse(f"nothing to resume (job is {job.status})")
    # the branch is what the job hands back: work that is not committed would be lost. Files
    # the job's own final check created are the exception: removed here, the check rewrites them.
    dirty = job.ws.dirty()
    untracked = set(job.ws.untracked())
    real = [p for p in dirty if not (p in job.check_artifacts and p in untracked)]
    if real:
        return job.refuse(f"commit or discard your changes in {job.ws.path} first: {_files(real)}")
    workspace.remove_untracked(job.ws, dirty)
    final_red = chunk is None and job.chunks and job.status == "red"
    done = None if final_red else _final_by_hand(job, chunk)  # final_red: _hand_fix(None) does it
    if done is not None:
        return done
    if job.status == "ask":
        job.question = None
        job.pending_answer = {"run_id": job.last_run_id, "answer": answer}
    elif chunk is not None and chunk.status == "gave_up":
        return _hand_fix(job, chunk)
    elif final_red:
        return _hand_fix(job, None)  # every chunk done, the final check stayed red
    else:  # infra, interrupt, timeout or a killed process: continue where it stopped
        # an answer whose resumed run never got recorded (infra, Ctrl-C) is retried as is
        answer = job.pending_answer["answer"] if job.pending_answer else None
        for c in job.chunks:
            if c.status in ("running", "asked"):
                c.status = "pending"
    job.status = "running"
    job.save_state()
    return _guarded(job, lambda: _body(job, answer))
