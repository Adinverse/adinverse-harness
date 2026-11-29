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


class _Job:
    def __init__(self, cfg: JobConfig, job_id: str, ws: workspace.Workspace, clock, sleep):
        self.cfg, self.job_id, self.ws = cfg, job_id, ws
        self.clock, self.sleep = clock, sleep
        self.start = clock()
        self.deadline = self.start + cfg.timeout_s
        self.dir = paths.job_dir(job_id)
        self.chunks: list[Chunk] = []
        self.index = 0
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
            "status": self.status, "last_run_id": self.last_run_id,
            "last_commit": self.last_commit, "baseline": self.baseline,
        })

    def chunk_row(self, chunk: Chunk) -> None:
        record.append_dataset({
            "kind": "chunk", "job_id": self.job_id, "n": chunk.n, "goal": chunk.goal,
            "check": chunk.check, "needs_thinking": chunk.needs_thinking,
            "outcome": chunk.status, "attempts": chunk.attempts,
            "plan_path": self.plan_paths.get(chunk.n),
            "run_ids": [a.get("run_id") for a in chunk.attempts],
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


def _decompose(job: _Job) -> str | None:
    """Fill job.chunks; return an infra outcome if adin is unavailable, else None."""
    cfg = job.cfg
    log: list[dict] = []
    brief_file = job.brief_file
    for attempt in (1, 2):
        res = adin.plan(cfg.task, job.ws.cwd, check=cfg.check, brief_file=brief_file,
                        decompose=True, max_chunks=cfg.max_chunks,
                        label=f"{job.job_id}/decompose", timeout_s=job.timeout())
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


def _attempt(job: _Job, chunk: Chunk, plan_file: Path | None) -> adin.AdinResult:
    """One `adin run` of the chunk, recorded as chunks/<n>/attempts/<k>.json."""
    res = adin.run(chunk.goal, chunk.check, job.ws.cwd, brief_file=job.brief_file,
                   plan_file=plan_file, label=f"{job.job_id}/{chunk.n}", timeout_s=job.timeout())
    k = len(chunk.attempts) + 1
    record.save_attempt(job.job_id, chunk, k, res)
    chunk.attempts.append({
        "k": k, "kind": "run", "run_id": res.data.get("run_id"), "exit_code": res.exit_code,
        "outcome": res.data.get("outcome"), "plan_file": str(plan_file) if plan_file else None,
    })
    if res.data.get("run_id"):
        job.last_run_id = res.data["run_id"]
    return res


def _think(job: _Job, chunk: Chunk) -> tuple[Path | None, str | None]:
    """`adin plan` for the chunk → (plan file or None, infra outcome or None)."""
    res = adin.plan(chunk.goal, job.ws.cwd, check=chunk.check, brief_file=job.brief_file,
                    label=f"{job.job_id}/{chunk.n}/plan", timeout_s=job.timeout())
    if res.exit_code in INFRA:
        return None, INFRA[res.exit_code]
    text = res.data.get("plan")
    if not res.ok or not isinstance(text, str) or not text.strip():
        return None, None  # execute without a plan rather than stop
    p = record.save_plan(job.job_id, chunk.n, text)
    job.plan_paths[chunk.n] = str(p)
    return p, None


def _run_chunk(job: _Job, chunk: Chunk) -> str:
    """Run one chunk to an outcome: green | red | ask | server_down | busy."""
    cfg = job.cfg
    chunk.status = "running"
    if chunk.check != cfg.check and not chunk.keep_green:
        rc, _ = run_check(chunk.check, job.ws.cwd)
        if rc == 0:  # already green: it proves nothing, use the final check
            chunk.check = cfg.check
            chunk.check_replaced = True
    job.save_state()

    plan_file = None
    if chunk.needs_thinking:
        plan_file, infra = _think(job, chunk)
        if infra:
            chunk.status = "pending"
            return infra
    res = _attempt(job, chunk, plan_file)
    job.save_state()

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
        return INFRA[res.exit_code]
    if res.exit_code == 3:
        chunk.status = "ask"
        job.question = res.data.get("question") or "(adin asked without a question)"
        return "ask"
    # red (exit 1, or anything unexpected). Task 8's recovery ladder goes here.
    chunk.status = "gave_up"
    job.save_state()
    job.chunk_row(chunk)
    return "red"


def _red_note(chunk: Chunk) -> str:
    last = chunk.attempts[-1] if chunk.attempts else {}
    return f"chunk {chunk.n} gave up (adin exit {last.get('exit_code')}, {last.get('outcome')})"


def _run_chunks(job: _Job) -> JobResult:
    infra = _decompose(job)
    if infra:
        return job.finish(infra, "adin unavailable during decomposition")
    job.save_state()
    for i, chunk in enumerate(job.chunks):
        job.index = i
        outcome = _run_chunk(job, chunk)
        if outcome != "green":
            note = _red_note(chunk) if outcome == "red" else f"stopped at chunk {chunk.n}"
            return job.finish(outcome, note)
    job.index = len(job.chunks)
    job.save_state()

    rc, _ = run_check(job.cfg.check, job.ws.cwd)
    if rc != 0:
        gap = Chunk(n="gap", goal="Make the check pass: " + job.cfg.task, check=job.cfg.check,
                    needs_thinking=True, keep_green=False)
        job.chunks.append(gap)
        job.index = len(job.chunks) - 1
        outcome = _run_chunk(job, gap)
        if outcome != "green":
            note = _red_note(gap) if outcome == "red" else "stopped at the gap chunk"
            return job.finish(outcome, note)
        job.index = len(job.chunks)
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
