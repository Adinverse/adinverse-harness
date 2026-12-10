import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from adinverse_harness import job, paths, report
from adinverse_harness.job import JobConfig
from tests.helpers import fake_adin, make_repo

CHECK_PY = '''import calc
cases = [("add", calc.total, (2, 3), 5), ("mul", calc.mul, (2, 3), 6)]
fails = 0
for name, fn, args, want in cases:
    if fn(*args) != want:
        print(f"FAIL: {name}")
        fails += 1
print(f"{len(cases) - fails} passed")
raise SystemExit(1 if fails else 0)
'''
BROKEN = "def total(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a + b\n"
HALF = "def total(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a + b\n"
FIXED = "def total(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
FINAL = "python3 check.py"
ADD_CHECK = 'python3 -c "import calc, sys; sys.exit(calc.total(2, 3) != 5)"'
MUL_CHECK = 'python3 -c "import calc, sys; sys.exit(calc.mul(2, 3) != 6)"'


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout


def status(cwd: Path) -> str:
    return git(cwd, "status", "--porcelain", "--untracked-files=all")


def decompose(chunk_list: list, exit_code: int = 0) -> dict:
    return {"cmd": "plan", "exit": exit_code,
            "json": {"run_id": "p0", "outcome": "planned", "chunks": chunk_list}}


def plan_entry(text: str, run_id: str = "p1") -> dict:
    return {"cmd": "plan", "exit": 0, "json": {"run_id": run_id, "outcome": "planned", "plan": text}}


def red_run(run_id: str, **extra) -> dict:
    return {"cmd": "run", "exit": 1, "json": {"run_id": run_id, "outcome": "red", **extra}}


def infra_run(code: int) -> dict:
    return {"cmd": "run", "exit": code,
            "json": {"outcome": {2: "server_down", 5: "busy"}[code]}}


def green_run(run_id: str, write: dict | None = None) -> dict:
    entry = {"cmd": "run", "exit": 0, "json": {"run_id": run_id, "outcome": "green"}}
    if write:
        entry["write"] = write
    return entry


TWO_CHUNKS = [
    {"goal": "fix total", "check": ADD_CHECK, "files": ["calc.py"]},
    {"goal": "fix mul", "check": MUL_CHECK, "files": ["calc.py"], "depends_on": [1]},
]
TWO_CHUNK_SCRIPT = [
    decompose(TWO_CHUNKS),
    green_run("r1", {"calc.py": HALF}),
    green_run("r2", {"calc.py": FIXED}),
]


def calc_repo(calc: str = BROKEN) -> Path:
    return make_repo({"calc.py": calc, "check.py": CHECK_PY, ".gitignore": "__pycache__/\n"})


class JobCase(unittest.TestCase):
    def setUp(self):
        # same-second, same-size rewrites of calc.py would otherwise hit a stale .pyc
        patch = mock.patch.dict(os.environ, {"PYTHONDONTWRITEBYTECODE": "1"})
        patch.start()
        self.addCleanup(patch.stop)

    def run_job(self, script, repo, check=FINAL, **kw):
        fake = fake_adin(script)
        calls = fake.__enter__()  # kept open for the test: the job home lives in its temp dir
        self.addCleanup(fake.__exit__, None, None, None)
        # fake time: sleeping is recorded and advances the clock, nothing really waits
        self.sleeps, now = [], [0.0]

        def sleep(s):
            self.sleeps.append(s)
            now[0] += s

        self.fake_calls, self.sleep, self.clock = calls, sleep, lambda: now[0]
        res = job.run_job(JobConfig(task="fix calc", check=check, cwd=repo, **kw),
                          sleep=sleep, clock=self.clock)
        return self.load(res)

    def resume(self, job_id, answer=None):
        """resume_job under the same fake adin (its script continues where the run left off)."""
        return self.load(job.resume_job(job_id, answer, sleep=self.sleep, clock=self.clock))

    def load(self, res):
        calls = self.fake_calls
        self.calls = calls()
        self.jdir = paths.job_dir(res.job_id)
        self.dataset = paths.home() / "dataset.jsonl"
        self.dataset_rows = ([json.loads(l) for l in self.dataset.read_text().splitlines()]
                             if self.dataset.exists() else [])
        self.files = {p.relative_to(self.jdir).as_posix()
                      for p in self.jdir.rglob("*") if "worktree" not in p.parts}
        self.state = json.loads((self.jdir / "state.json").read_text())
        return res


class JobTests(JobCase):
    def test_two_chunks_green(self):
        repo = calc_repo()
        before = status(repo)
        head = git(repo, "rev-parse", "HEAD")
        res = self.run_job(TWO_CHUNK_SCRIPT, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual([c.status for c in res.chunks], ["green", "green"])
        wt = Path(res.worktree)
        base = git(wt, "merge-base", "HEAD", "main").strip()
        self.assertEqual(len(git(wt, "rev-list", f"{base}..HEAD").split()), 2)
        self.assertEqual(status(repo), before)
        self.assertEqual(git(repo, "rev-parse", "HEAD"), head)
        for f in ("task.json", "decompose.json", "chunks/1/attempts/1.json",
                  "chunks/2/attempts/1.json", "final.json", "diff", "state.json"):
            self.assertIn(f, self.files)
        self.assertEqual(len(self.dataset_rows), 3)
        self.assertEqual([r["kind"] for r in self.dataset_rows], ["chunk", "chunk", "job"])
        self.assertEqual(self.dataset_rows[-1]["green_chunks"], 2)
        self.assertEqual(self.dataset_rows[0]["run_ids"], ["r1"])
        self.assertIn("a * b", Path(res.diff_path).read_text())
        self.assertEqual(self.state["status"], "green")
        # each chunk run happened in the worktree with the job label
        run_calls = [c for c in self.calls if c[0] == "run"]
        self.assertEqual(run_calls[0][run_calls[0].index("--label") + 1], f"{res.job_id}/1")
        self.assertEqual(run_calls[0][run_calls[0].index("--check") + 1], ADD_CHECK)

    def test_needs_thinking_calls_plan_then_run_with_plan_file(self):
        repo = calc_repo()
        script = [
            decompose([{"goal": "fix calc", "check": FINAL, "needs_thinking": True}]),
            {"cmd": "plan", "exit": 0, "json": {"run_id": "p1", "outcome": "planned",
                                                 "plan": "1. change the operators"}},
            green_run("r1", {"calc.py": FIXED}),
        ]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c[0] for c in self.calls], ["plan", "plan", "run"])
        self.assertIn("--decompose", self.calls[0])
        self.assertNotIn("--decompose", self.calls[1])
        run = self.calls[2]
        plan_file = run[run.index("--plan-file") + 1]
        self.assertTrue(plan_file.endswith("chunks/1/plan.md"), plan_file)
        self.assertEqual(Path(plan_file).read_text().strip(), "1. change the operators")

    def test_bad_decomposition_falls_back_to_whole_task(self):
        repo = calc_repo()
        script = [
            decompose([]),
            decompose([]),
            {"cmd": "plan", "exit": 0, "json": {"run_id": "p1", "outcome": "planned", "plan": "do it"}},
            green_run("r1", {"calc.py": FIXED}),
        ]
        res = self.run_job(script, repo, brief="use plain python")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c[0] for c in self.calls], ["plan", "plan", "plan", "run"])
        self.assertIn("--decompose", self.calls[1])
        self.assertNotIn("--decompose", self.calls[2])
        retry_brief = self.calls[1][self.calls[1].index("--brief") + 1]
        self.assertTrue(retry_brief.endswith("brief-retry.md"), retry_brief)
        text = (self.jdir / "brief-retry.md").read_text()
        self.assertIn("use plain python", text)
        self.assertIn("Your previous decomposition was unusable", text)
        self.assertEqual(len(res.chunks), 1)
        self.assertEqual(res.chunks[0].goal, "fix calc")

    def test_plan_decisions_reach_the_job_report(self):
        from adinverse_harness import report
        repo = calc_repo()
        dec = [{"decision": "Name field like the status field", "basis": "pattern", "from": "status.py"}]
        script = [
            decompose([]),
            decompose([]),
            {"cmd": "plan", "exit": 0, "json": {"run_id": "p1", "outcome": "planned", "plan": "do it",
                                                "decisions": dec, "questions": ["which dialog?"]}},
            green_run("r1", {"calc.py": FIXED}),
        ]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(res.decisions, [dict(dec[0], chunk="1")])
        self.assertEqual(res.questions, ["which dialog?"])
        text = report.render_text(res)
        self.assertIn("decided: Name field like the status field (pattern: status.py)", text)
        self.assertIn("? unanswered: which dialog?", text)
        self.assertEqual(report.to_dict(res)["decisions"], res.decisions)

    def test_env_broken_baseline(self):
        repo = calc_repo()
        res = self.run_job([], repo, check="definitely-not-a-command")
        self.assertEqual(res.outcome, "env_broken")
        self.assertEqual(res.exit_code, 4)
        self.assertEqual(self.calls, [])

    def test_missing_module_baseline_is_not_env_broken(self):
        repo = make_repo({"check.py": "import not_written_yet\n", ".gitignore": "__pycache__/\n"})
        script = [decompose([{"goal": "write it", "check": "python3 check.py"}]),
                  green_run("r1", {"not_written_yet.py": "X = 1\n"})]
        res = self.run_job(script, repo, check="python3 check.py")
        self.assertNotEqual(res.exit_code, 4, res.note)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertIn("--decompose", self.calls[0])

    def test_file_not_found_in_test_output_is_not_env_broken(self):
        check_py = "open('fixtures/data.txt')\n"
        repo = make_repo({"check.py": check_py, ".gitignore": "__pycache__/\n"})
        script = [decompose([{"goal": "add fixture", "check": "python3 check.py"}]),
                  green_run("r1", {"fixtures/data.txt": "x\n"})]
        res = self.run_job(script, repo, check="python3 check.py")
        self.assertNotEqual(res.exit_code, 4, res.note)
        self.assertEqual(res.outcome, "green", res.note)

    def test_env_broken_rule(self):
        self.assertTrue(job.env_broken(127, "", "definitely-not-a-command"))
        self.assertTrue(job.env_broken(126, "", "./run.sh"))
        self.assertTrue(job.env_broken(2, "sh: 1: npx: not found", "npx jest"))
        self.assertTrue(job.env_broken(1, "bash: pytest: command not found", "CI=1 pytest -q"))
        self.assertFalse(job.env_broken(2, "sh: 1: npx: not found", "echo npx"))
        self.assertFalse(job.env_broken(1, "ModuleNotFoundError: No module named 'x'", "pytest"))
        self.assertFalse(job.env_broken(1, "No such file or directory: 'a.txt'", "pytest"))
        self.assertFalse(job.env_broken(1, "jest: 3 tests not found", "npx jest"))
        self.assertFalse(job.env_broken(0, "npx: not found", "npx jest"))

    def test_baseline_green_chunk_check_replaced(self):
        repo = calc_repo()
        script = [decompose([{"goal": "fix calc", "check": "true"}]),
                  green_run("r1", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertTrue(res.chunks[0].check_replaced)
        self.assertTrue(self.state["chunks"][0]["check_replaced"])
        run = self.calls[1]
        self.assertEqual(run[run.index("--check") + 1], FINAL)

    def test_all_green_but_empty_diff_is_red(self):
        repo = calc_repo(FIXED)
        script = [decompose([{"goal": "fix calc", "check": FINAL, "keep_green": True}]),
                  green_run("r1")]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "red")
        self.assertEqual(res.exit_code, 1)
        self.assertIn("no change", res.note)

    def test_dirty_worktree_at_finish_is_red(self):
        repo = calc_repo()
        check = FINAL + " && touch stray.txt"
        real = job.workspace.Workspace.commit

        def commit(ws, *a, **kw):  # real dirt left behind after the chunk commit
            sha = real(ws, *a, **kw)
            (ws.path / "leftover.txt").write_text("l\n")
            return sha

        with mock.patch.object(job.workspace.Workspace, "commit", autospec=True,
                               side_effect=commit):
            res = self.run_job([decompose([{"goal": "fix calc", "check": check}]),
                                green_run("r1", {"calc.py": FIXED})], repo, check=check)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertIn("leftover.txt", res.note)
        self.assertNotIn("stray.txt", res.note)  # the final check's own file is tolerated
        self.assertNotIn("calc.py", res.note)

    def test_final_check_artifact_does_not_block_green(self):
        repo = calc_repo()
        check = FINAL + " && date > stray.txt"
        # the chunk checks less than the job does, so the harness runs the final check itself
        res = self.run_job([decompose([{"goal": "fix calc", "check": FINAL}]),
                            green_run("r1", {"calc.py": FIXED})], repo, check=check)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        wt = Path(res.worktree)
        self.assertTrue((wt / "stray.txt").exists())
        committed = git(wt, "log", "--name-only", "--format=", f"{self.state['workspace']['base']}..HEAD")
        self.assertIn("calc.py", committed)
        self.assertNotIn("stray.txt", committed)
        self.assertIn("stray.txt", self.state["check_artifacts"])
        self.assertNotIn("stray.txt", (self.jdir / "diff").read_text())

    def test_final_check_skipped_when_the_only_chunk_just_ran_it(self):
        repo = calc_repo()
        check = "date >> runs.txt; " + FINAL
        res = self.run_job([decompose([{"goal": "fix calc", "check": check}]),
                            green_run("r1", {"calc.py": FIXED})], repo, check=check)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        runs = (Path(res.worktree) / "runs.txt").read_text().splitlines()
        self.assertEqual(len(runs), 1)  # the baseline only: the chunk's green run covered the final check

    def test_unrestored_files_end_the_job_red(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  {"cmd": "run", "exit": 1, "write": {"calc.py": HALF},
                   "json": {"run_id": "r1", "outcome": "red", "unrestored": ["calc.py"]}}]
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertIn("could not restore", res.note)
        self.assertIn("calc.py", res.note)
        self.assertEqual(res.chunks[0].attempts[-1]["unrestored"], ["calc.py"])
        self.assertEqual(res.chunks[0].status, "pending")
        self.assertEqual(len(self.calls), 2)  # no replan on top of unrestored edits

    def test_red_chunk_gives_up_and_lists_remaining(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  {"cmd": "run", "exit": 1, "json": {"run_id": "r1", "outcome": "red"}}]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "red")
        self.assertEqual(res.exit_code, 1)
        self.assertEqual([c.status for c in res.chunks], ["gave_up", "pending"])
        data = json.loads(report.render_json(res))
        self.assertEqual([r["n"] for r in data["remaining"]], ["1", "2"])
        self.assertIn("remaining:", report.render_text(res))

    def test_ask_stops_job(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}}]
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("ask", 3))
        self.assertEqual(res.question, "which sign?")
        self.assertEqual(self.state["last_run_id"], "r9")
        self.assertEqual(self.state["status"], "ask")
        self.assertEqual(self.state["chunks"][0]["status"], "asked")
        self.assertEqual(self.state["index"], 0)

    def test_server_down_and_busy(self):
        for code, outcome in ((2, "server_down"), (5, "busy")):
            repo = calc_repo()
            script = [decompose(TWO_CHUNKS),
                      {"cmd": "run", "exit": code, "json": {"outcome": outcome}}]
            res = self.run_job(script, repo, wait_s=0)
            self.assertEqual((res.outcome, res.exit_code), (outcome, code))

    def test_red_final_check_adds_gap_chunk(self):
        repo = calc_repo()
        script = [
            decompose([{"goal": "fix total", "check": ADD_CHECK}]),
            green_run("r1", {"calc.py": HALF}),
            {"cmd": "plan", "exit": 0, "json": {"run_id": "p2", "outcome": "planned", "plan": "fix mul"}},
            green_run("r2", {"calc.py": FIXED}),
        ]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1", "gap"])
        self.assertTrue(res.chunks[1].goal.startswith("Make the check pass: "))
        gap_run = self.calls[3]
        self.assertEqual(gap_run[gap_run.index("--check") + 1], FINAL)

    def test_red_gap_chunk_state_index_points_at_gap(self):
        repo = calc_repo()
        script = [
            decompose([{"goal": "fix total", "check": ADD_CHECK}]),
            green_run("r1", {"calc.py": HALF}),
            {"cmd": "plan", "exit": 0, "json": {"run_id": "p2", "outcome": "planned", "plan": "x"}},
            {"cmd": "run", "exit": 1, "json": {"run_id": "r2", "outcome": "red"}},
        ]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "red")
        self.assertEqual(self.state["chunks"][self.state["index"]]["n"], "gap")

    def test_report_text_and_json(self):
        repo = calc_repo()
        res = self.run_job(TWO_CHUNK_SCRIPT, repo)
        text = report.render_text(res)
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertIn("GREEN", lines[0])
        self.assertIn(res.job_id, lines[0])
        self.assertIn("branch: harness/", text)
        self.assertIn("worktree:", text)
        self.assertIn("diff:", text)
        data = json.loads(report.render_json(res))
        for key in ("job_id", "outcome", "exit_code", "branch", "worktree", "diff_path", "chunks",
                    "remaining", "question", "note", "seconds"):
            self.assertIn(key, data)
        self.assertEqual(data["chunks"][0], {"n": "1", "goal": "fix total", "outcome": "green",
                                             "attempts": 1})
        self.assertEqual(data["remaining"], [])


ONE_CHUNK = [{"goal": "fix calc", "check": FINAL}]
SPLIT_TWO = [{"goal": "fix total", "check": ADD_CHECK}, {"goal": "fix mul", "check": MUL_CHECK}]


def kinds(chunk) -> list[str]:
    return [a["kind"] for a in chunk.attempts]


class LadderTests(JobCase):
    def decompose_calls(self) -> list:
        return [c for c in self.calls if "--decompose" in c]

    def test_red_then_replan_green(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  red_run("r1", check_detail="FAIL: mul", files=[{"path": "calc.py"}]),
                  plan_entry("use * in mul"),
                  green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo, brief="keep it small")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(kinds(res.chunks[0]), ["execute", "replan"])
        self.assertEqual([c[0] for c in self.calls], ["plan", "run", "plan", "run"])
        replan = self.calls[2]
        self.assertNotIn("--decompose", replan)
        brief = replan[replan.index("--brief") + 1].lstrip("@")
        self.assertTrue(brief.endswith("chunks/1/replan-brief.md"), brief)
        text = Path(brief).read_text()
        self.assertTrue(text.startswith("keep it small\n\n# Previous attempt failed\n"), text)
        self.assertIn("FAIL: mul", text)
        self.assertIn("Files touched: calc.py", text)
        run2 = self.calls[3]
        plan_file = run2[run2.index("--plan-file") + 1]
        self.assertEqual(Path(plan_file).read_text().strip(), "use * in mul")
        self.assertEqual(self.state["status"], "green")

    def test_red_replan_red_then_split_green(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  red_run("r1"), plan_entry("try again"), red_run("r2"),
                  decompose(SPLIT_TWO),
                  green_run("r3", {"calc.py": HALF}), green_run("r4", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1.1", "1.2"])
        self.assertEqual([c.status for c in res.chunks], ["green", "green"])
        split = self.decompose_calls()[1]
        self.assertEqual(split[split.index("--max-chunks") + 1], "4")
        self.assertEqual([c["n"] for c in self.state["chunks"]], ["1.1", "1.2"])
        parents = {p["n"]: p for p in self.state["parents"]}
        self.assertEqual(parents["1"]["status"], "green")
        self.assertEqual(kinds(job.Chunk.from_dict(parents["1"])), ["execute", "replan"])
        self.assertEqual(self.state["index"], 2)
        self.assertIn("1", [r.get("n") for r in self.dataset_rows if r["kind"] == "chunk"])

    def test_split_child_red_gives_up_without_second_split(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  red_run("r1"), plan_entry("again"), red_run("r2"),
                  decompose(SPLIT_TWO),
                  red_run("r3"), plan_entry("child again"), red_run("r4"),
                  decompose(SPLIT_TWO)]  # must not be used
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(len(self.decompose_calls()), 2)
        data = json.loads(report.render_json(res))
        self.assertEqual([r["n"] for r in data["remaining"]], ["1.1", "1.2", "2"])
        self.assertEqual(kinds(res.chunks[0]), ["execute", "replan"])
        self.assertEqual(res.chunks[0].status, "gave_up")
        parents = {p["n"]: p for p in self.state["parents"]}
        self.assertEqual(parents["1"]["status"], "gave_up")
        self.assertEqual(self.state["chunks"][self.state["index"]]["n"], "1.1")

    def test_split_with_one_child_gives_up(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  red_run("r1"), plan_entry("again"), red_run("r2"),
                  decompose(SPLIT_TWO[:1])]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "red")
        self.assertEqual([c.n for c in res.chunks], ["1", "2"])
        self.assertEqual([c.status for c in res.chunks], ["gave_up", "pending"])
        self.assertEqual(len(self.calls), 5)

    def test_server_down_retried_with_backoff(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK), infra_run(2), infra_run(2),
                  green_run("r1", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.sleeps, [30, 60])
        self.assertEqual(res.chunks[0].attempts[:2],
                         [{"kind": "infra", "exit_code": 2, "slept": 30},
                          {"kind": "infra", "exit_code": 2, "slept": 60}])
        self.assertEqual(kinds(res.chunks[0]), ["infra", "infra", "execute"])
        self.assertEqual(json.loads(report.render_json(res))["chunks"][0]["attempts"], 1)
        self.assertIn("chunks/1/attempts/1.json", self.files)

    def test_busy_past_wait_is_exit_5(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK)] + [infra_run(5)] * 4
        res = self.run_job(script, repo, wait_s=100)
        self.assertEqual((res.outcome, res.exit_code), ("busy", 5))
        self.assertEqual(self.sleeps, [30, 60])
        self.assertEqual(len([c for c in self.calls if c[0] == "run"]), 3)
        self.assertEqual(res.chunks[0].status, "pending")
        self.assertEqual(self.state["index"], 0)

    def test_backoff_caps_at_240(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK)] + [infra_run(2)] * 6 + [green_run("r1", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.sleeps, [30, 60, 120, 240, 240, 240])

    def test_decompose_infra_retried_and_counted(self):
        repo = calc_repo()
        script = [{"cmd": "plan", "exit": 2, "json": {"outcome": "server_down"}},
                  decompose(ONE_CHUNK), green_run("r1", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.sleeps, [30])
        self.assertEqual(self.state["infra_retries"], 1)

    def test_think_plan_infra_retried(self):
        repo = calc_repo()
        script = [decompose([{"goal": "fix calc", "check": FINAL, "needs_thinking": True}]),
                  {"cmd": "plan", "exit": 5, "json": {"outcome": "busy"}},
                  plan_entry("do it"), green_run("r1", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.sleeps, [30])
        self.assertEqual(kinds(res.chunks[0]), ["infra", "execute"])

    def test_job_timeout_before_adin_call(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS)] + [infra_run(2)] * 5
        res = self.run_job(script, repo, timeout_s=100)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(res.note, "job timed out")
        self.assertEqual(self.sleeps, [30, 60, 120])  # 210s > 100s: no fourth call
        self.assertEqual(len([c for c in self.calls if c[0] == "run"]), 3)
        self.assertEqual([c.status for c in res.chunks], ["pending", "pending"])
        data = json.loads(report.render_json(res))
        self.assertEqual([r["n"] for r in data["remaining"]], ["1", "2"])
        self.assertEqual(self.state["index"], 0)

    def test_gap_chunk_when_final_red(self):
        # gap red then replan green
        repo = calc_repo()
        script = [decompose([{"goal": "fix total", "check": ADD_CHECK}]),
                  green_run("r1", {"calc.py": HALF}),
                  plan_entry("fix mul"), red_run("r2"),
                  plan_entry("really fix mul"), green_run("r3", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1", "gap"])
        self.assertEqual(kinds(res.chunks[1]), ["execute", "replan"])
        # gap red through the whole ladder (split gives one child) → red
        repo = calc_repo()
        script = [decompose([{"goal": "fix total", "check": ADD_CHECK}]),
                  green_run("r1", {"calc.py": HALF}),
                  plan_entry("fix mul"), red_run("r2"),
                  plan_entry("really fix mul"), red_run("r3"),
                  decompose(SPLIT_TWO[1:])]
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(len(self.decompose_calls()), 2)
        self.assertEqual(res.chunks[-1].status, "gave_up")
        self.assertEqual(self.state["chunks"][self.state["index"]]["n"], "gap")

    def test_gap_chunk_split_children(self):
        repo = calc_repo()
        script = [decompose([{"goal": "fix total", "check": ADD_CHECK}]),
                  green_run("r1", {"calc.py": HALF}),
                  plan_entry("fix mul"), red_run("r2"),
                  plan_entry("really fix mul"), red_run("r3"),
                  decompose([{"goal": "fix mul a", "check": MUL_CHECK},
                             {"goal": "check all", "check": FINAL, "keep_green": True}]),
                  green_run("r4", {"calc.py": FIXED}), green_run("r5")]
        res = self.run_job(script, repo)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1", "gap.1", "gap.2"])
        self.assertEqual({p["n"]: p["status"] for p in self.state["parents"]}, {"gap": "green"})

    def test_split_gap_green_children_but_final_red_is_red(self):
        repo = calc_repo()
        script = [decompose([{"goal": "fix total", "check": ADD_CHECK}]),
                  green_run("r1", {"calc.py": HALF}),
                  plan_entry("fix mul"), red_run("r2"),
                  plan_entry("really fix mul"), red_run("r3"),
                  decompose([{"goal": "write notes a", "check": "test -f notes-a.txt"},
                             {"goal": "write notes b", "check": "test -f notes-b.txt"}]),
                  green_run("r4", {"notes-a.txt": "a\n"}), green_run("r5", {"notes-b.txt": "b\n"})]
        res = self.run_job(script, repo)
        self.assertEqual([c.n for c in res.chunks], ["1", "gap.1", "gap.2"])
        self.assertEqual([c.status for c in res.chunks], ["green", "green", "green"])
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertIn("final check", res.note)
        self.assertEqual(self.state["status"], "red")


GIVE_UP_FIRST = [decompose(TWO_CHUNKS),
                 red_run("r1"), plan_entry("again"), red_run("r2"),
                 decompose(SPLIT_TWO[:1])]
# chunk 1 green, gap chunk splits into two green children, final check stays red
FINAL_RED = [decompose([{"goal": "fix total", "check": ADD_CHECK}]),
             green_run("r1", {"calc.py": HALF}),
             plan_entry("fix mul"), red_run("r2"),
             plan_entry("really fix mul"), red_run("r3"),
             decompose([{"goal": "write notes a", "check": "test -f notes-a.txt"},
                        {"goal": "write notes b", "check": "test -f notes-b.txt"}]),
             green_run("r4", {"notes-a.txt": "a\n"}), green_run("r5", {"notes-b.txt": "b\n"})]


def commit_in(wt: Path, files: dict, msg: str = "claude fix") -> str:
    for rel, content in files.items():
        (wt / rel).write_text(content)
    git(wt, "add", "-A")
    git(wt, "commit", "-q", "-m", msg)
    return git(wt, "rev-parse", "HEAD").strip()


class ResumeTests(JobCase):
    def rows(self, kind):
        return [r for r in self.dataset_rows if r["kind"] == kind]

    def calls_after(self, n):
        return [c[0] for c in self.calls[n:]]

    def test_resume_answer_continues(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}},
                  green_run("r9", {"calc.py": HALF}),
                  green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual(res.exit_code, 3)
        self.assertEqual(self.state["question"], "which sign?")
        res = self.resume(res.job_id, "use plus")
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        resumed = self.calls[2]
        self.assertEqual(resumed[:5], ["run", "--resume", "r9", "--answer", "use plus"])
        self.assertEqual([c.status for c in res.chunks], ["green", "green"])
        self.assertEqual(kinds(res.chunks[0]), ["execute", "execute"])
        self.assertTrue(res.chunks[0].attempts[1]["resumed"])
        self.assertEqual([r["n"] for r in self.rows("chunk")], ["1", "2"])  # 1 gets its row now
        self.assertEqual(len(self.rows("job")), 2)
        self.assertEqual(self.state["status"], "green")
        self.assertIsNone(res.question)

    def test_resume_answer_red_continues_ladder_at_replan(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}},
                  red_run("r9", check_detail="FAIL: mul"),
                  plan_entry("use * in mul"), green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        res = self.resume(res.job_id, "use plus")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.calls_after(2), ["run", "plan", "run"])
        self.assertEqual(kinds(res.chunks[0]), ["execute", "execute", "replan"])
        brief = self.calls[3][self.calls[3].index("--brief") + 1].lstrip("@")
        self.assertIn("FAIL: mul", Path(brief).read_text())

    def test_answer_survives_infra_on_resume(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}},
                  infra_run(2),
                  green_run("r9", {"calc.py": HALF}), green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo, wait_s=0)
        res = self.resume(res.job_id, "use plus")
        self.assertEqual((res.outcome, res.exit_code), ("server_down", 2))
        self.assertEqual(self.state["pending_answer"], {"run_id": "r9", "answer": "use plus"})
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        for i in (2, 3):
            self.assertEqual(self.calls[i][:5], ["run", "--resume", "r9", "--answer", "use plus"])
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(kinds(res.chunks[0]), ["execute", "infra", "execute"])
        self.assertIsNone(self.state["pending_answer"])

    def test_answer_survives_interrupt_on_resume(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}},
                  green_run("r9", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        with mock.patch.object(job.adin, "resume", side_effect=KeyboardInterrupt):
            res = self.resume(res.job_id, "use plus")
        self.assertEqual(res.exit_code, 130)
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.calls[2][:5], ["run", "--resume", "r9", "--answer", "use plus"])

    def mark_running(self, job_id, pid):
        p = paths.job_dir(job_id) / "state.json"
        st = json.loads(p.read_text())
        st["status"], st["pid"] = "running", pid
        p.write_text(json.dumps(st))

    def test_resume_running_job_with_dead_pid(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS), infra_run(2),
                  green_run("r1", {"calc.py": HALF}), green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo, wait_s=0)
        self.assertEqual(self.state["pid"], os.getpid())
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.mark_running(res.job_id, dead.pid)
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)

    def test_resume_running_job_with_live_pid_refused(self):
        repo = calc_repo()
        res = self.run_job([decompose(TWO_CHUNKS), infra_run(2)], repo, wait_s=0)
        live = subprocess.Popen(["sleep", "30"])
        self.addCleanup(live.wait)
        self.addCleanup(live.kill)
        self.mark_running(res.job_id, live.pid)
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn(f"job is still running (pid {live.pid})", res.note)
        self.assertEqual(self.state["status"], "running")
        self.assertEqual(len(self.calls), 2)

    def test_resume_without_answer_exit_4(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}}]
        res = self.run_job(script, repo)
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn("--answer is required", res.note)
        self.assertEqual(res.question, "which sign?")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.state["status"], "ask")
        self.assertEqual(len(self.rows("job")), 1)

    def test_resume_after_hand_fix_records_claude_fix(self):
        repo = calc_repo()
        res = self.run_job(GIVE_UP_FIRST + [green_run("r3", {"calc.py": FIXED})], repo)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        wt = Path(res.worktree)
        sha = commit_in(wt, {"calc.py": HALF})
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        self.assertEqual([c.status for c in res.chunks], ["fixed_by_hand", "green"])
        fix = self.rows("claude_fix")
        self.assertEqual(len(fix), 1)
        self.assertEqual({k: fix[0][k] for k in ("job_id", "chunk", "goal")},
                         {"job_id": res.job_id, "chunk": "1", "goal": "fix total"})
        self.assertIn("+    return a + b", fix[0]["diff"])
        self.assertNotIn("a * b", fix[0]["diff"])
        self.assertEqual(self.calls_after(5), ["run"])  # only chunk 2
        self.assertEqual(len(self.rows("job")), 2)
        self.assertEqual(self.rows("job")[0]["outcome"], "red")
        self.assertEqual(json.loads(report.render_json(res))["remaining"], [])
        self.assertNotEqual(self.state["last_commit"], sha)
        self.assertEqual(self.state["last_commit"], git(wt, "rev-parse", "HEAD").strip())

    def test_resume_timed_out_job_after_full_hand_fix_is_green(self):
        repo = calc_repo()
        res = self.run_job([decompose(TWO_CHUNKS)] + [infra_run(2)] * 5, repo, timeout_s=100)
        self.assertEqual((res.outcome, res.note), ("red", "job timed out"))
        wt = Path(res.worktree)
        commit_in(wt, {"calc.py": FIXED})
        n = len(self.calls)
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        self.assertEqual(len(self.calls), n)  # no adin call
        self.assertEqual([c.status for c in res.chunks], ["fixed_by_hand", "fixed_by_hand"])
        fix = self.rows("claude_fix")
        self.assertEqual(len(fix), 1)
        self.assertEqual(fix[0]["chunk"], "final")
        self.assertIn("a * b", fix[0]["diff"])
        self.assertEqual(json.loads(report.render_json(res))["remaining"], [])
        self.assertEqual(self.state["last_commit"], git(wt, "rev-parse", "HEAD").strip())

    def test_resume_gave_up_with_fix_for_everything_skips_later_chunks(self):
        repo = calc_repo()
        res = self.run_job(GIVE_UP_FIRST, repo)
        commit_in(Path(res.worktree), {"calc.py": FIXED})
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        self.assertEqual(len(self.calls), 5)  # chunk 2 never went to adin
        self.assertEqual([c.status for c in res.chunks], ["fixed_by_hand", "fixed_by_hand"])
        fix = self.rows("claude_fix")
        self.assertEqual([(r["chunk"], r["goal"]) for r in fix], [("1", "fix total")])
        self.assertIn("a * b", fix[0]["diff"])

    def test_resume_hand_fix_still_red_exit_1(self):
        repo = calc_repo()
        res = self.run_job(GIVE_UP_FIRST, repo)
        commit_in(Path(res.worktree), {"notes.txt": "not a fix\n"})
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(self.rows("claude_fix"), [])
        self.assertEqual(len(self.rows("job")), 1)
        self.assertEqual(self.state["chunks"][0]["status"], "gave_up")
        self.assertEqual(len(self.calls), 5)

    def test_resume_without_new_commit_exit_4(self):
        repo = calc_repo()
        res = self.run_job(GIVE_UP_FIRST, repo)
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn(f"commit your fix in {res.worktree} first", res.note)
        self.assertEqual(self.state["status"], "red")
        self.assertEqual(len(self.rows("job")), 1)

    def test_resume_refuses_dirty_worktree(self):
        repo = calc_repo()
        res = self.run_job(GIVE_UP_FIRST + [green_run("r3", {"calc.py": FIXED})], repo)
        wt = Path(res.worktree)
        commit_in(wt, {"notes.txt": "n\n"})
        (wt / "calc.py").write_text(FIXED)  # the real fix, never committed
        (wt / "stray.txt").write_text("s\n")
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn(f"commit or discard your changes in {wt} first", res.note)
        self.assertIn("calc.py", res.note)
        self.assertIn("stray.txt", res.note)
        self.assertEqual(self.state["status"], "red")
        self.assertEqual(self.rows("claude_fix"), [])
        self.assertEqual(len(self.calls), 5)

    def test_artifact_after_red_does_not_block_resume(self):
        repo = calc_repo()
        check = FINAL + "; rc=$?; date > stray.txt; exit $rc"
        res = self.run_job(FINAL_RED, repo, check=check)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        wt = Path(res.worktree)
        self.assertTrue((wt / "stray.txt").exists())
        (wt / "calc.py").write_text(FIXED)
        git(wt, "add", "calc.py")
        git(wt, "commit", "-q", "-m", "claude fix")
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        committed = git(wt, "log", "--name-only", "--format=", f"{self.state['workspace']['base']}..HEAD")
        self.assertNotIn("stray.txt", committed)

    def test_resume_refuses_tracked_change_beside_artifact(self):
        repo = calc_repo()
        check = FINAL + "; rc=$?; date > stray.txt; exit $rc"
        res = self.run_job(FINAL_RED, repo, check=check)
        wt = Path(res.worktree)
        (wt / "calc.py").write_text(FIXED)  # never committed
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn("calc.py", res.note)
        self.assertTrue((wt / "stray.txt").exists())  # a refusal changes nothing

    def test_resume_refuses_dirty_worktree_after_interrupt(self):
        repo = calc_repo()
        with mock.patch.object(job.adin, "run", side_effect=KeyboardInterrupt):
            res = self.run_job([decompose(TWO_CHUNKS)], repo)
        (Path(res.worktree) / "calc.py").write_text(HALF)  # half-finished model edit
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn("commit or discard your changes", res.note)
        self.assertEqual(self.state["status"], "interrupted")

    def test_resume_nothing_to_resume(self):
        repo = calc_repo()
        res = self.run_job(TWO_CHUNK_SCRIPT, repo)
        res = self.resume(res.job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn("nothing to resume", res.note)
        self.assertEqual(self.state["status"], "green")

    def test_interrupt_saves_state(self):
        repo = calc_repo()
        with mock.patch.object(job.adin, "run", side_effect=KeyboardInterrupt):
            res = self.run_job([decompose(TWO_CHUNKS)], repo)
        self.assertEqual((res.outcome, res.exit_code), ("interrupted", 130))
        self.assertEqual(self.state["status"], "interrupted")
        self.assertTrue(Path(res.worktree).is_dir())
        self.assertEqual(self.state["chunks"][0]["status"], "pending")
        self.assertIn("final.json", self.files)

    def test_interrupt_names_files_adin_could_not_restore(self):
        repo = calc_repo()
        err = KeyboardInterrupt()
        err.unrestored = ["calc.py"]
        with mock.patch.object(job.adin, "run", side_effect=err):
            res = self.run_job([decompose(TWO_CHUNKS)], repo)
        self.assertEqual(res.outcome, "interrupted")
        self.assertIn("not restored: calc.py", res.note)

    def test_adin_exit_130_is_interrupted_and_spends_no_rung(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  {"cmd": "run", "exit": 130, "json": {"run_id": "r1", "outcome": "interrupted",
                                                        "unrestored": []}},
                  green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("interrupted", 130))
        self.assertEqual(self.state["status"], "interrupted")
        self.assertEqual(self.state["chunks"][0]["status"], "pending")
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        self.assertEqual(self.calls_after(2), ["run"])  # execute again, not a replan
        self.assertEqual(kinds(res.chunks[0]), ["execute", "execute"])

    def test_adin_exit_130_on_answered_run_keeps_the_answer(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK),
                  {"cmd": "run", "exit": 3, "json": {"run_id": "r9", "outcome": "ask",
                                                      "question": "which sign?"}},
                  {"cmd": "run", "exit": 130, "json": {"run_id": "r9", "outcome": "interrupted"}},
                  green_run("r9", {"calc.py": FIXED})]
        res = self.run_job(script, repo)
        res = self.resume(res.job_id, "use plus")
        self.assertEqual((res.outcome, res.exit_code), ("interrupted", 130))
        self.assertEqual(self.state["pending_answer"], {"run_id": "r9", "answer": "use plus"})
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        for i in (2, 3):
            self.assertEqual(self.calls[i][:5], ["run", "--resume", "r9", "--answer", "use plus"])

    def test_adin_exit_4_is_env_broken(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS),
                  {"cmd": "run", "exit": 4, "json": {"outcome": "error",
                                                      "message": "adin run: no such repo"}}]
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("env_broken", 4))
        self.assertIn("adin run: no such repo", res.note)
        self.assertEqual(len(self.calls), 2)  # no replan
        self.assertEqual(self.state["chunks"][0]["status"], "pending")

    def test_adin_plan_exit_4_is_env_broken(self):
        repo = calc_repo()
        script = [{"cmd": "plan", "exit": 4, "json": {"outcome": "error", "message": "bad flag"}}]
        res = self.run_job(script, repo)
        self.assertEqual((res.outcome, res.exit_code), ("env_broken", 4))
        self.assertIn("bad flag", res.note)
        self.assertEqual(len(self.calls), 1)

    def test_resume_interrupted_restarts_chunk(self):
        repo = calc_repo()
        with mock.patch.object(job.adin, "run", side_effect=KeyboardInterrupt):
            res = self.run_job(TWO_CHUNK_SCRIPT, repo)
        res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        self.assertEqual(self.calls_after(1), ["run", "run"])
        self.assertEqual(kinds(res.chunks[0]), ["execute"])

    def test_interrupt_during_resume(self):
        repo = calc_repo()
        res = self.run_job([decompose(TWO_CHUNKS), infra_run(2)], repo, wait_s=0)
        self.assertEqual(res.outcome, "server_down")
        with mock.patch.object(job.adin, "run", side_effect=KeyboardInterrupt):
            res = self.resume(res.job_id)
        self.assertEqual((res.outcome, res.exit_code), ("interrupted", 130))
        self.assertEqual(self.state["status"], "interrupted")
        self.assertEqual(self.state["chunks"][0]["status"], "pending")

    def test_resume_does_not_repeat_used_rungs(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK), red_run("r1", check_detail="FAIL: mul"),
                  {"cmd": "plan", "exit": 5, "json": {"outcome": "busy"}},
                  plan_entry("use *"), green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo, wait_s=0)
        self.assertEqual((res.outcome, res.exit_code), ("busy", 5))
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.calls_after(3), ["plan", "run"])  # replan, not a second execute
        self.assertNotIn("--decompose", self.calls[3])
        self.assertEqual(kinds(res.chunks[0]), ["execute", "infra", "replan"])
        brief = self.calls[3][self.calls[3].index("--brief") + 1].lstrip("@")
        self.assertIn("FAIL: mul", Path(brief).read_text())

    def test_resume_replan_without_plan_goes_to_split(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS), red_run("r1"),
                  {"cmd": "plan", "exit": 1, "json": {"outcome": "no_plan"}},
                  {"cmd": "plan", "exit": 2, "json": {"outcome": "server_down"}},
                  decompose(SPLIT_TWO),
                  green_run("r3", {"calc.py": HALF}), green_run("r4", {"calc.py": FIXED}),
                  green_run("r5")]
        res = self.run_job(script, repo, wait_s=0)
        self.assertEqual(res.outcome, "server_down")
        res = self.resume(res.job_id)
        self.assertIn("--decompose", self.calls[4])  # straight to split
        self.assertEqual([c.n for c in res.chunks], ["1.1", "1.2", "2"])

    def test_resume_split_child_keeps_parent_bookkeeping(self):
        repo = calc_repo()
        script = [decompose(ONE_CHUNK), red_run("r1"), plan_entry("again"), red_run("r2"),
                  decompose(SPLIT_TWO), green_run("r3", {"calc.py": HALF}), infra_run(5),
                  green_run("r4", {"calc.py": FIXED})]
        res = self.run_job(script, repo, wait_s=0)
        self.assertEqual(res.outcome, "busy")
        self.assertEqual({p["n"]: p["status"] for p in self.state["parents"]}, {"1": "split"})
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual({p["n"]: p["status"] for p in self.state["parents"]}, {"1": "green"})
        self.assertEqual([r["n"] for r in self.rows("chunk")], ["1.1", "1.2", "1"])

    def test_resume_server_down_continues(self):
        repo = calc_repo()
        script = [decompose(TWO_CHUNKS), infra_run(2),
                  green_run("r1", {"calc.py": HALF}), green_run("r2", {"calc.py": FIXED})]
        res = self.run_job(script, repo, wait_s=0)
        self.assertEqual((res.outcome, res.exit_code), ("server_down", 2))
        self.assertEqual(self.rows("chunk"), [])
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([r["n"] for r in self.rows("chunk")], ["1", "2"])

    def test_resume_after_decompose_server_down(self):
        repo = calc_repo()
        script = [{"cmd": "plan", "exit": 2, "json": {"outcome": "server_down"}},
                  decompose(ONE_CHUNK), green_run("r1", {"calc.py": FIXED})]
        res = self.run_job(script, repo, wait_s=0)
        self.assertEqual(res.outcome, "server_down")
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertIn("--decompose", self.calls[1])

    def test_last_commit_follows_harness_commits(self):
        repo = calc_repo()
        res = self.run_job(TWO_CHUNK_SCRIPT, repo)
        self.assertEqual(self.state["last_commit"],
                         git(Path(res.worktree), "rev-parse", "HEAD").strip())

    def test_all_green_final_red_report_and_resume(self):
        repo = calc_repo()
        res = self.run_job(FINAL_RED, repo)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        want = [{"n": "final", "goal": f"make the final check pass: {FINAL}"}]
        self.assertEqual(json.loads(report.render_json(res))["remaining"], want)
        self.assertIn("remaining: final make the final check pass", report.render_text(res))
        final_json = json.loads((self.jdir / "final.json").read_text())
        self.assertEqual(final_json["remaining"], want)
        job_id, wt = res.job_id, Path(res.worktree)

        res = self.resume(job_id)
        self.assertEqual(res.exit_code, 4)
        self.assertIn(f"commit your fix in {wt} first", res.note)

        commit_in(wt, {"notes-c.txt": "c\n"})
        res = self.resume(job_id)
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(self.rows("claude_fix"), [])

        commit_in(wt, {"calc.py": FIXED})
        res = self.resume(job_id)
        self.assertEqual((res.outcome, res.exit_code), ("green", 0), res.note)
        fix = self.rows("claude_fix")
        self.assertEqual(len(fix), 1)
        self.assertEqual(fix[0]["chunk"], "final")
        self.assertEqual(fix[0]["goal"], f"make the final check pass: {FINAL}")
        self.assertIn("a * b", fix[0]["diff"])
        self.assertIn("notes-c.txt", fix[0]["diff"])
        self.assertEqual(len(self.rows("job")), 2)
        self.assertEqual(len(self.calls), 9)  # no adin call on resume


if __name__ == "__main__":
    unittest.main()
