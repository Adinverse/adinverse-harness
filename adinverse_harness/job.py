"""One harness job: worktree, baseline, decompose, chunks in order, final check, report."""
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import adin, chunks as chunks_mod, paths, record, workspace
from .chunks import BadDecomposition, Chunk

EXIT_CODES = {"green": 0, "red": 1, "server_down": 2, "ask": 3, "env_broken": 4, "busy": 5,
              "interrupted": 130}
INFRA = {2: "server_down", 5: "busy"}
CHECK_TIMEOUT_S = 600
RETRY_HEADER = "\n\n# Your previous decomposition was unusable\n"
FAILED_HEADER = "\n\n# Previous attempt failed\n"
BACKOFF_S = (30, 60, 120, 240)  # then 240 for every later retry
SPLIT_MAX_CHUNKS = 4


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


class _TimedOut(Exception):
    """The job's timeout_s deadline passed before an adin call."""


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
        self.baseline = ""
        self.plan_paths: dict[str, str] = {}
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
        })

    def chunk_row(self, chunk: Chunk) -> None:
        record.append_dataset({
            "kind": "chunk", "job_id": self.job_id, "n": chunk.n, "goal": chunk.goal,
            "check": chunk.check, "needs_thinking": chunk.needs_thinking,
            "outcome": chunk.status, "attempts": chunk.attempts,
            "plan_path": self.plan_paths.get(chunk.n),
            "run_ids": [a.get("run_id") for a in chunk.attempts if a.get("kind") != "infra"],
        })

    def finish(self, outcome: str, note: str = "") -> JobResult:
        self.status = outcome
        diff_path = self.dir / "diff"
        diff_path.write_text(self.ws.diff())
        res = JobResult(
            job_id=self.job_id, outcome=outcome, exit_code=EXIT_CODES[outcome],
            chunks=self.chunks, branch=self.ws.branch, worktree=str(self.ws.path),
            diff_path=str(diff_path), question=self.question, note=note,
            seconds=self.clock() - self.start,
        )
        self.save_state()
        record.save_final(self.job_id, res)
        record.append_dataset({
            "kind": "job", "job_id": self.job_id, "task": self.cfg.task, "check": self.cfg.check,
            "submitter": self.cfg.submitter, "repo": str(self.ws.source), "outcome": outcome,
            "chunks": len(self.chunks),
            "green_chunks": sum(c.status == "green" for c in self.chunks),
            "seconds": round(res.seconds, 1),
        })
        return res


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
    log: list[dict] = []
    brief_file = job.brief_file
    for attempt in (1, 2):
        res = _call(job, adin.plan, cfg.task, job.ws.cwd, check=cfg.check, brief_file=brief_file,
                    decompose=True, max_chunks=cfg.max_chunks, label=f"{job.job_id}/decompose")
        log.append({"attempt": attempt, "exit_code": res.exit_code, "data": res.data})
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


def _attempt(job: _Job, chunk: Chunk, plan_file: Path | None,
             kind: str = "execute") -> adin.AdinResult:
    """One `adin run` of the chunk (after any infra retries), recorded as chunks/<n>/attempts/<k>.json.

    An infra result that outlasted the wait is already on chunk.attempts as kind "infra".
    """
    res = _call(job, adin.run, chunk.goal, chunk.check, job.ws.cwd, chunk=chunk,
                brief_file=job.brief_file, plan_file=plan_file, label=f"{job.job_id}/{chunk.n}")
    if res.exit_code in INFRA:
        return res
    k = sum(a.get("kind") != "infra" for a in chunk.attempts) + 1
    record.save_attempt(job.job_id, chunk, k, res)
    chunk.attempts.append({
        "k": k, "kind": kind, "run_id": res.data.get("run_id"), "exit_code": res.exit_code,
        "outcome": res.data.get("outcome"), "plan_file": str(plan_file) if plan_file else None,
    })
    if res.data.get("run_id"):
        job.last_run_id = res.data["run_id"]
    return res


def _think(job: _Job, chunk: Chunk, brief_file: Path | None = None, stage: str = "plan",
           name: str = "plan.md") -> tuple[Path | None, str | None]:
    """`adin plan` for the chunk → (plan file or None, infra outcome or None)."""
    res = _call(job, adin.plan, chunk.goal, job.ws.cwd, chunk=chunk, check=chunk.check,
                brief_file=brief_file or job.brief_file, label=f"{job.job_id}/{chunk.n}/{stage}")
    if res.exit_code in INFRA:
        return None, INFRA[res.exit_code]
    text = res.data.get("plan")
    if not res.ok or not isinstance(text, str) or not text.strip():
        return None, None
    p = record.save_plan(job.job_id, chunk.n, text, name)
    job.plan_paths[chunk.n] = str(p)
    return p, None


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


def _split(job: _Job, chunk: Chunk, brief_file: Path) -> tuple[list[Chunk], str | None]:
    """`adin plan --decompose` on this chunk alone → (children, infra outcome or None).

    Fewer than 2 usable children means no split (empty list).
    """
    res = _call(job, adin.plan, chunk.goal, job.ws.cwd, chunk=chunk, check=chunk.check,
                brief_file=brief_file, decompose=True, max_chunks=SPLIT_MAX_CHUNKS,
                label=f"{job.job_id}/{chunk.n}/split")
    if res.exit_code in INFRA:
        return [], INFRA[res.exit_code]
    raw = res.data.get("chunks")
    children: list[Chunk] = []
    if res.ok:
        try:
            children = chunks_mod.validate(raw if isinstance(raw, list) else [], chunk.check,
                                           prefix=f"{chunk.n}.", max_chunks=SPLIT_MAX_CHUNKS)
        except BadDecomposition:
            children = []
    record.save_split(job.job_id, chunk.n, {"exit_code": res.exit_code, "data": res.data},
                      children)
    return (children if len(children) >= 2 else []), None


def _settle(job: _Job, chunk: Chunk, res: adin.AdinResult) -> str | None:
    """Outcome of a run that ends the chunk (green | ask | infra), or None when it was red."""
    if res.ok:
        sha = job.ws.commit(f"harness {chunk.n}: {chunk.goal[:60]}")
        if sha:
            job.last_commit = sha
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


def _run_chunk(job: _Job, chunk: Chunk) -> str:
    """Run one chunk to an outcome: green | red | ask | server_down | busy | split.

    Red goes up the recovery ladder, each rung at most once: replan, split (top-level
    chunks only; depth 1), give up. "split" means job.chunks[job.index] is now the
    first child and the chunk itself moved to job.parents.
    """
    cfg = job.cfg
    chunk.status = "running"
    if chunk.check != cfg.check and not chunk.keep_green:
        rc, _ = run_check(chunk.check, job.ws.cwd)
        if rc == 0:  # already green: it proves nothing, use the final check
            chunk.check = cfg.check
            chunk.check_replaced = True
    job.save_state()

    def pending(infra: str) -> str:
        chunk.status = "pending"
        job.save_state()
        return infra

    plan_file = None
    if chunk.needs_thinking:
        plan_file, infra = _think(job, chunk)
        if infra:
            return pending(infra)
    res = _attempt(job, chunk, plan_file)
    job.save_state()
    outcome = _settle(job, chunk, res)
    if outcome:
        return outcome

    # a. replan with the failure, then execute again
    brief = _failure_brief(job, chunk, res.data, "replan-brief.md")
    plan_file, infra = _think(job, chunk, brief, "replan", "replan-plan.md")
    if infra:
        return pending(infra)
    if plan_file is not None:
        res = _attempt(job, chunk, plan_file, "replan")
        job.save_state()
        outcome = _settle(job, chunk, res)
        if outcome:
            return outcome

    # b. split into 2-4 children, run in its place (children are never split again)
    if not _is_child(chunk):
        brief = _failure_brief(job, chunk, res.data, "split-brief.md")
        children, infra = _split(job, chunk, brief)
        if infra:
            return pending(infra)
        if children:
            chunk.status = "split"
            job.parents.append(chunk)
            job.chunks[job.index:job.index + 1] = children
            job.save_state()
            return "split"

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
    if parent is None:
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
    runs = [a for a in chunk.attempts if a.get("kind") != "infra"]
    last = runs[-1] if runs else {}
    return f"chunk {chunk.n} gave up (adin exit {last.get('exit_code')}, {last.get('outcome')})"


def _run_from_index(job: _Job) -> str:
    """Run job.chunks from job.index; index stays on the chunk that stopped the job."""
    while job.index < len(job.chunks):
        chunk = job.chunks[job.index]
        outcome = _run_chunk(job, chunk)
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


def _run_chunks(job: _Job) -> JobResult:
    try:
        infra = _decompose(job)
        if infra:
            return job.finish(infra, "adin unavailable during decomposition")
        job.save_state()
        outcome = _run_from_index(job)
        if outcome != "green":
            return job.finish(outcome, _stop_note(job, outcome))

        rc, _ = run_check(job.cfg.check, job.ws.cwd)
        if rc != 0:
            gap = Chunk(n="gap", goal="Make the check pass: " + job.cfg.task, check=job.cfg.check,
                        needs_thinking=True, keep_green=False)
            job.chunks.append(gap)
            outcome = _run_from_index(job)
            if outcome != "green":
                return job.finish(outcome, _stop_note(job, outcome))
            # a split gap's children carry the model's own checks, so green children prove
            # nothing: re-run the final check
            rc, _ = run_check(job.cfg.check, job.ws.cwd)
        if rc != 0:
            return job.finish("red", f"final check `{job.cfg.check}` still red after the gap "
                                     f"chunk (exit {rc})")
    except _TimedOut:
        for c in job.chunks:
            if c.status == "running":
                c.status = "pending"
        return job.finish("red", "job timed out")
    # the only green exit: a harness-run final check just passed, and the diff is non-empty
    if not job.ws.diff().strip():
        return job.finish("red", "no change: every chunk was green but the branch diff is empty")
    return job.finish("green")


def run_job(cfg: JobConfig, *, sleep=time.sleep, clock=time.monotonic) -> JobResult:
    """Run a whole job. Raises workspace.NotARepo when cfg.cwd is not a git checkout."""
    job_id = paths.new_job_id()
    ws = workspace.create(Path(cfg.cwd), job_id)
    job = _Job(cfg, job_id, ws, clock, sleep)
    record.save_task(job_id, cfg, ws)
    job.save_state()
    try:
        try:
            workspace.provision(ws)
        except workspace.EnvBroken as e:
            return job.finish("env_broken", str(e))
        rc, out = run_check(cfg.check, ws.cwd)
        if env_broken(rc, out, cfg.check):
            return job.finish("env_broken", f"baseline check `{cfg.check}` could not run "
                                            f"(exit {rc}): {out.strip()[-500:]}")
        job.baseline = "green" if rc == 0 else "red"
        job.save_state()
        return _run_chunks(job)
    except KeyboardInterrupt:
        return job.finish("interrupted", f"interrupted; worktree left at {ws.path}")
