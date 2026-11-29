import contextlib
import io
import json
import signal
import subprocess
import sys
import tempfile
import time
import os
import unittest
from pathlib import Path
from unittest import mock

from adinverse_harness import cli, paths
from tests.helpers import fake_adin, harness_home, make_repo
from tests.test_job import FINAL, ONE_CHUNK, TWO_CHUNK_SCRIPT, calc_repo, decompose

ROOT = Path(__file__).resolve().parent.parent


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def go(repo, *extra):
    return run_cli("run", "fix calc", "--check", FINAL, "--repo", str(repo), *extra)


class CliTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1"})
        p.start()
        self.addCleanup(p.stop)

    def test_run_json_exit_code_matches(self):
        repo = calc_repo()
        with fake_adin(TWO_CHUNK_SCRIPT):
            code, out, _ = go(repo, "--json")
        data = json.loads(out)
        self.assertEqual(code, data["exit_code"])

    def test_run_brief_from_file(self):
        repo = calc_repo()
        brief = Path(tempfile.mkdtemp()) / "b.md"
        brief.write_text("use the calc module")
        with fake_adin(TWO_CHUNK_SCRIPT):
            code, out, _ = go(repo, "--brief", f"@{brief}")
            jid = out.split()[2]
            self.assertEqual((paths.job_dir(jid) / "brief.md").read_text(), "use the calc module")
            code, _, err = go(repo, "--brief", "@/nonexistent/x")
        self.assertEqual(code, 4)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_status_lists_jobs(self):
        repo = calc_repo()
        with fake_adin(TWO_CHUNK_SCRIPT):
            _, out, _ = go(repo, "--json")
            jid = json.loads(out)["job_id"]
            code, out, _ = run_cli("status")
            self.assertEqual(code, 0)
            self.assertIn(jid, out)
            self.assertIn("green", out)
            self.assertIn("2/2", out)
            code, out, _ = run_cli("status", jid)
            self.assertIn("GREEN", out)
            code, out, _ = run_cli("show", jid)
            self.assertIn("adin visualize --run r1", out)
            code, _, err = run_cli("status", "nope")
            self.assertEqual(code, 4)

    def test_clean_removes_worktree(self):
        repo = calc_repo()
        with fake_adin(TWO_CHUNK_SCRIPT):
            _, out, _ = go(repo, "--json")
            d = json.loads(out)
            self.assertTrue(Path(d["worktree"]).exists())
            code, out, _ = run_cli("clean", d["job_id"])
        self.assertEqual(code, 0)
        self.assertFalse(Path(d["worktree"]).exists())
        self.assertIn("branch", out)

    def test_clean_refuses_running(self):
        repo = calc_repo()
        with fake_adin(TWO_CHUNK_SCRIPT):
            _, out, _ = go(repo, "--json")
            jid = json.loads(out)["job_id"]
            sp = paths.job_dir(jid) / "state.json"
            st = json.loads(sp.read_text())
            st["status"], st["pid"] = "running", 1  # pid 1 is alive
            sp.write_text(json.dumps(st))
            code, _, err = run_cli("clean", jid)
        self.assertEqual(code, 4)
        self.assertIn("running", err)

    def test_stats_counts(self):
        with harness_home() as home:
            rows = [
                {"kind": "job", "job_id": "a", "outcome": "green", "seconds": 600, "infra_retries": 1},
                {"kind": "chunk", "job_id": "a", "n": "1", "outcome": "green", "attempts": [{"kind": "execute"}]},
                {"kind": "chunk", "job_id": "a", "n": "2", "outcome": "green",
                 "attempts": [{"kind": "execute"}, {"kind": "replan"}, {"kind": "infra"}]},
                {"kind": "chunk", "job_id": "a", "n": "3", "outcome": "green", "attempts": [{"kind": "execute"}]},
                {"kind": "chunk", "job_id": "a", "n": "4", "outcome": "gave_up", "attempts": []},
                {"kind": "claude_fix", "job_id": "a", "chunk": "4"},
                {"kind": "chunk", "job_id": "old", "n": "1", "outcome": "gave_up", "attempts": [],
                 "ts": "2000-01-01T00:00:00+0000"},
            ]
            (home / "dataset.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            code, out, _ = run_cli("stats", "--since", "7d")
        self.assertEqual(code, 0)
        for line in ("jobs: 1", "local coverage: 3/4 chunks green locally (75%)",
                     "saved by replan: 1", "saved by split: 0", "gave up: 1",
                     "claude fixes: 1", "infra retries: 2", "median job minutes: 10"):
            self.assertIn(line, out)

    def test_bad_duration_exit_4(self):
        code, _, err = run_cli("run", "x", "--check", "true", "--wait", "soon")
        self.assertEqual(code, 4)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertEqual(run_cli("stats", "--since", "xx")[0], 4)

    def test_not_a_repo_exit_4(self):
        with fake_adin([]):
            code, _, err = run_cli("run", "x", "--check", "true", "--repo", tempfile.mkdtemp())
        self.assertEqual(code, 4)

    def test_resume_unknown_job_exit_4(self):
        with harness_home():
            self.assertEqual(run_cli("resume", "nope")[0], 4)

    def test_entry_script_help(self):
        r = subprocess.run([sys.executable, str(ROOT / "adin-harness"), "--help"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn("run", r.stdout)


class SignalTest(unittest.TestCase):
    def test_sigterm_lets_adin_restore_before_exit(self):
        repo = calc_repo()
        tmp = Path(tempfile.mkdtemp(prefix="harness-sig-"))
        started, cleaned = tmp / "started", tmp / "cleaned"
        script = [decompose(ONE_CHUNK),
                  {"cmd": "run", "trap": {"started": str(started), "cleaned": str(cleaned),
                                          "cleanup_s": 1, "sleep": 30}}]
        with fake_adin(script):
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "adin-harness"), "run", "fix calc", "--check", FINAL,
                 "--repo", str(repo), "--json"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            self.addCleanup(lambda: proc.poll() is None and proc.kill())
            deadline = time.monotonic() + 20
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started.exists(), "fake adin never started")
            proc.send_signal(signal.SIGTERM)
            out, err = proc.communicate(timeout=40)
            self.assertEqual(proc.returncode, 130, err)
            self.assertTrue(cleaned.exists(), "adin was killed before it could restore")
            jid = json.loads(out)["job_id"]
            st = json.loads((paths.job_dir(jid) / "state.json").read_text())
        self.assertEqual(st["status"], "interrupted")
        self.assertEqual(st["chunks"][0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
