import contextlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

FAKE = Path(__file__).resolve().parent / "fake_adin.py"


def make_repo(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="harness-repo-"))
    git = ["git", "-C", str(root)]
    subprocess.run(git + ["init", "-q", "-b", "main"], check=True)
    subprocess.run(git + ["config", "user.name", "Test"], check=True)
    subprocess.run(git + ["config", "user.email", "test@example.com"], check=True)
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return root


@contextlib.contextmanager
def fake_adin(script: list[dict]):
    """Point the harness at the fake adin; yield calls() -> list of argv lists."""
    with tempfile.TemporaryDirectory(prefix="harness-fake-") as tmp:
        script_path = Path(tmp) / "script.json"
        script_path.write_text(json.dumps(script))
        calls_path = Path(str(script_path) + ".calls")
        home = Path(tmp) / "home"
        saved = {k: os.environ.get(k) for k in
                 ("ADIN_HARNESS_ADIN", "FAKE_ADIN_SCRIPT", "ADIN_HARNESS_HOME")}
        os.environ["ADIN_HARNESS_ADIN"] = str(FAKE)
        os.environ["FAKE_ADIN_SCRIPT"] = str(script_path)
        os.environ["ADIN_HARNESS_HOME"] = str(home)

        def calls() -> list[list[str]]:
            if not calls_path.exists():
                return []
            return [json.loads(l) for l in calls_path.read_text().splitlines() if l]

        try:
            yield calls
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


@contextlib.contextmanager
def harness_home():
    """Point ADIN_HARNESS_HOME at a throwaway dir; yield its Path."""
    with tempfile.TemporaryDirectory(prefix="harness-home-") as tmp:
        saved = os.environ.get("ADIN_HARNESS_HOME")
        os.environ["ADIN_HARNESS_HOME"] = tmp
        try:
            yield Path(tmp)
        finally:
            if saved is None:
                os.environ.pop("ADIN_HARNESS_HOME", None)
            else:
                os.environ["ADIN_HARNESS_HOME"] = saved
