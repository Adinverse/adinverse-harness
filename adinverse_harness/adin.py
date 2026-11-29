"""Thin subprocess wrapper around the `adin` CLI (always via --json)."""
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import paths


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


def _invoke(args: list[str], repo: Path) -> AdinResult:
    cmd = [paths.adin_bin(), *args, "--json", "--wait", "1m"]
    try:
        proc = subprocess.run(
            cmd, cwd=str(repo), capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
        )
    except OSError as e:
        return AdinResult(1, {"outcome": "error", "message": str(e)}, str(e))
    tail = _tail(proc.stderr)
    try:
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except ValueError:
        code = 1 if proc.returncode == 0 else proc.returncode
        return AdinResult(code, {"outcome": "error", "message": tail}, tail)
    return AdinResult(proc.returncode, data, tail)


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
