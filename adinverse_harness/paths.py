import os
import secrets
import time
from pathlib import Path


def home() -> Path:
    raw = os.environ.get("ADIN_HARNESS_HOME")
    p = Path(raw) if raw else Path.home() / ".local" / "share" / "adinverse-harness"
    p.mkdir(parents=True, exist_ok=True)
    return p


def job_dir(job_id: str) -> Path:
    return home() / "jobs" / job_id


def new_job_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


def adin_bin() -> str:
    return os.environ.get("ADIN_HARNESS_ADIN") or "adin"
