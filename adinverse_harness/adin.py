"""Thin subprocess wrapper around the `adin` CLI (always via --json)."""
import json
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

STOP_GRACE_S = 30  # how long an interrupted adin gets to restore its files before it is killed


@dataclass
class AdinResult:
    exit_code: int
    data: dict = field(default_factory=dict)
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _tail(text: str, n: int = 20) -> str:
    return "\n".join((text or "").splitlines()[-n:])


def _parse(code: int, stdout: str, stderr: str) -> AdinResult:
    tail = _tail(stderr)
    try:
        data = json.loads(stdout)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        return AdinResult(1 if code == 0 else code, {"outcome": "error", "message": tail}, tail)
    return AdinResult(code, data, tail)


def _stop(proc: subprocess.Popen) -> AdinResult | None:
    """Ctrl-C reached the harness: pass one SIGINT to adin, let it restore, kill only as a last resort.

    adin runs in its own session, so the terminal's Ctrl-C reaches it only through here, once: a
    second SIGINT must not cut its restore short. Further Ctrl-Cs on the harness keep waiting.
    """
    if proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + STOP_GRACE_S
    while True:
        try:
            out, err = proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
            return _parse(proc.returncode, out or "", err or "")
        except KeyboardInterrupt:
            continue
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            return None


def _invoke(args: list[str], repo: Path) -> AdinResult:
    cmd = [paths.adin_bin(), *args, "--json", "--wait", "1m"]
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError as e:
        return AdinResult(1, {"outcome": "error", "message": str(e)}, str(e))
    try:
        out, err = proc.communicate()
    except KeyboardInterrupt as e:
        res = _stop(proc)
        e.unrestored = list((res.data.get("unrestored") or []) if res else ["? (adin was killed)"])
        raise
    return _parse(proc.returncode, out or "", err or "")


def _common(args: list[str], brief_file, label, timeout_s) -> None:
    if brief_file is not None:
        args += ["--brief", f"@{brief_file}"]
    if label:
        args += ["--label", label]
    if timeout_s is not None:
        args += ["--timeout", f"{timeout_s}s"]


def plan(goal: str, repo: Path, *, check: str | None = None,
         brief_file: Path | None = None, decompose: bool = False,
         max_chunks: int = 12, steps: int = 8, label: str = "",
         timeout_s: int | None = None) -> AdinResult:
    args = ["plan", goal]
    if check:
        args += ["--check", check]
    args += ["--steps", str(steps)]
    if decompose:
        args += ["--decompose", "--max-chunks", str(max_chunks)]
    _common(args, brief_file, label, timeout_s)
    return _invoke(args, repo)


def run(goal: str, check: str, repo: Path, *, brief_file: Path | None = None,
        plan_file: Path | None = None, label: str = "",
        timeout_s: int | None = None) -> AdinResult:
    args = ["run", goal, "--check", check]
    if plan_file is not None:
        args += ["--plan-file", str(plan_file)]
    _common(args, brief_file, label, timeout_s)
    return _invoke(args, repo)


def resume(run_id: str, answer: str, repo: Path, *, label: str = "",
           timeout_s: int | None = None) -> AdinResult:
    args = ["run", "--resume", run_id, "--answer", answer]
    _common(args, None, label, timeout_s)
    return _invoke(args, repo)
