"""adin-harness command line."""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

from . import job, paths, plan, record, report, stats, workspace
from .chunks import Chunk
from .job import EXIT_CODES, JobConfig, JobResult, NoSuchJob

USAGE_EXIT = 4


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def parse_duration(text: str) -> int:
    """Seconds from `90s`, `30m`, `2h`, `1h30m` or a plain number."""
    t = text.strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return int(float(t))
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", t)
    if not t or not m:
        raise UsageError(f"bad duration {text!r} (use 90s, 30m, 2h, 1h30m)")
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def _since(text: str) -> timedelta:
    m = re.fullmatch(r"(\d+)d", text.strip().lower())
    if m:
        return timedelta(days=int(m.group(1)))
    return timedelta(seconds=parse_duration(text))


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="adin-harness", description="Run big coding tasks as chunks through adin.")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_Parser)
    r = sub.add_parser("run", help="start a job")
    r.add_argument("task")
    r.add_argument("--check", required=True)
    r.add_argument("--brief", default="", help="text, or @file")
    r.add_argument("--repo", default=".")
    r.add_argument("--wait", default="30m")
    r.add_argument("--timeout", default="2h")
    r.add_argument("--submitter", default="claude")
    r.add_argument("--plan", default="", help="superpowers plan.md: chunks come from its tasks, ordered by layer")
    r.add_argument("--spec", action="store_true",
                   help="with --plan: a read-only spec step per task first (rules, conventions, patterns)")
    r.add_argument("--json", action="store_true")
    s = sub.add_parser("resume", help="continue a stopped job")
    s.add_argument("id")
    s.add_argument("--answer")
    s.add_argument("--json", action="store_true")
    st = sub.add_parser("status", help="list jobs, or report one")
    st.add_argument("id", nargs="?")
    sh = sub.add_parser("show", help="report with every chunk's adin run ids")
    sh.add_argument("id")
    c = sub.add_parser("clean", help="remove a job's worktree")
    c.add_argument("id")
    sa = sub.add_parser("stats", help="how much the local model handled")
    sa.add_argument("--since", default="7d")
    return p


def _brief(text: str) -> str:
    if not text.startswith("@"):
        return text
    try:
        return Path(text[1:]).read_text()
    except OSError as e:
        raise UsageError(f"cannot read brief file {text[1:]}: {e.strerror or e}") from None


def _plan(arg: str) -> str:
    """Absolute path of a readable plan with at least one task ("" without --plan)."""
    if not arg:
        return ""
    p = Path(arg).resolve()
    try:
        tasks = plan.parse(p.read_text())
    except OSError as e:
        raise UsageError(f"cannot read plan file {arg}: {e.strerror or e}") from None
    if not tasks:
        raise UsageError(f"no tasks in {arg} (expected '### Task N: ...' or '## ' headings)")
    return str(p)


class _Term:
    """While active, SIGTERM acts like Ctrl-C so the job finishes as `interrupted`."""

    def __enter__(self):
        def handler(signum, frame):
            raise KeyboardInterrupt
        try:
            self.old = signal.signal(signal.SIGTERM, handler)
        except ValueError:  # not the main thread
            self.old = None
        return self

    def __exit__(self, *exc):
        if self.old is not None:
            signal.signal(signal.SIGTERM, self.old)


def _emit(res: JobResult, as_json: bool) -> int:
    print(report.render_json(res) if as_json else report.render_text(res))
    return res.exit_code


def _view(job_id: str) -> JobResult:
    """A JobResult for a stored job, from state.json and (when finished) final.json."""
    d = paths.job_dir(job_id)
    try:
        st = record.load_state(job_id)
    except FileNotFoundError:
        raise NoSuchJob(f"no job {job_id}") from None
    final = {}
    if (d / "final.json").exists():
        final = json.loads((d / "final.json").read_text())
    outcome = final.get("outcome") or st["status"]
    return JobResult(
        job_id=job_id, outcome=outcome, exit_code=final.get("exit_code", EXIT_CODES.get(outcome, 1)),
        chunks=[Chunk.from_dict(c) for c in st.get("chunks", [])],
        branch=st["workspace"]["branch"], worktree=st["workspace"]["path"],
        diff_path=final.get("diff_path") or str(d / "diff"),
        question=final.get("question") or st.get("question"), note=final.get("note", ""),
        seconds=final.get("seconds", 0.0), check=st["cfg"]["check"], review=final.get("review"))


def _age(seconds: float) -> str:
    s = int(seconds)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


def _cmd_status(job_id: str | None) -> int:
    if job_id:
        print(report.render_text(_view(job_id)))
        return 0
    states = sorted((paths.home() / "jobs").glob("*/state.json"),
                    key=lambda p: p.stat().st_mtime, reverse=True)[:10]
    now = time.time()
    for p in states:
        v = _view(p.parent.name)
        green = sum(c.status in ("green", "fixed_by_hand") for c in v.chunks)
        print(f"{v.job_id}  {v.outcome}  {green}/{len(v.chunks)}  {_age(now - p.stat().st_mtime)}")
    return 0


def _cmd_show(job_id: str) -> int:
    v = _view(job_id)
    print(report.render_text(v))
    print("attempts:")
    for c in v.chunks:
        ids = [a.get("run_id") or "-" for a in c.runs()]
        print(f"  {c.n} {c.status}: " + (", ".join(f"{a.get('kind')} {i}" for a, i
                                                   in zip(c.runs(), ids)) or "no adin runs"))
    seen = [a.get("run_id") for c in v.chunks for a in c.runs() if a.get("run_id")]
    if seen:
        print(f"replay: adin visualize --run {seen[-1]}")
        for rid in seen[:-1]:
            print(f"        adin visualize --run {rid}")
    return 0


def _cmd_clean(job_id: str) -> int:
    try:
        st = record.load_state(job_id)
    except FileNotFoundError:
        raise NoSuchJob(f"no job {job_id}") from None
    if st.get("status") == "running" and job._alive(st.get("pid")):
        raise UsageError(f"job {job_id} is still running (pid {st.get('pid')}); not cleaning")
    ws = job.workspace_from_state(job_id, st)
    workspace.remove(ws)
    kept = subprocess.run(["git", "-C", str(ws.source), "rev-parse", "--verify", "-q",
                           f"refs/heads/{ws.branch}"], capture_output=True).returncode == 0
    print(f"removed worktree {ws.path}")
    print(f"branch {ws.branch} " + ("kept (not merged)" if kept else "deleted (merged)"))
    return 0


def _dispatch(a) -> int:
    if a.cmd == "run":
        cfg = JobConfig(task=a.task, check=a.check, cwd=Path(a.repo), brief=_brief(a.brief),
                        submitter=a.submitter, wait_s=parse_duration(a.wait),
                        timeout_s=parse_duration(a.timeout), plan_file=_plan(a.plan), spec=a.spec)
        with _Term():
            return _emit(job.run_job(cfg), a.json)
    if a.cmd == "resume":
        with _Term():
            return _emit(job.resume_job(a.id, a.answer), a.json)
    if a.cmd == "status":
        return _cmd_status(a.id)
    if a.cmd == "show":
        return _cmd_show(a.id)
    if a.cmd == "clean":
        return _cmd_clean(a.id)
    print(stats.render(stats.compute(_since(a.since))))
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        return _dispatch(args)
    except SystemExit as e:  # --help
        return e.code if isinstance(e.code, int) else 0
    except (UsageError, NoSuchJob, workspace.NotARepo) as e:
        print(f"adin-harness: {e}", file=sys.stderr)
        return USAGE_EXIT
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001
        if os.environ.get("ADIN_HARNESS_DEBUG") == "1":
            raise
        print(f"adin-harness: ERROR {type(e).__name__}: {e}".splitlines()[0], file=sys.stderr)
        return 1
