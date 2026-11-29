import re
import unittest
from pathlib import Path

from adinverse_harness import adin, paths
from tests.helpers import fake_adin, make_repo


class AdinWrapperTests(unittest.TestCase):
    def test_run_passes_flags_and_parses_json(self):
        repo = make_repo({"a.txt": "x"})
        plan = repo / "plan.md"
        script = [{"cmd": "run", "exit": 0, "json": {"outcome": "green", "run_id": "r1"}}]
        with fake_adin(script) as calls:
            res = adin.run("goal", "true", repo, plan_file=plan)
            argv = calls()[0]
        self.assertTrue(res.ok)
        self.assertEqual(res.data["run_id"], "r1")
        self.assertIn("--json", argv)
        self.assertIn("--check", argv)
        i = argv.index("--plan-file")
        self.assertEqual(argv[i + 1], str(plan))

    def test_non_json_output_is_a_red_attempt(self):
        repo = make_repo({"a.txt": "x"})
        with fake_adin([{"cmd": "run", "exit": 0, "raw": "Traceback..."}]):
            res = adin.run("goal", "true", repo)
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(res.data["outcome"], "error")
        self.assertFalse(res.ok)

    def test_plan_decompose_flag(self):
        repo = make_repo({"a.txt": "x"})
        with fake_adin([{"cmd": "plan", "exit": 0, "json": {"outcome": "ok"}}]) as calls:
            adin.plan("goal", repo, decompose=True)
            argv = calls()[0]
        self.assertIn("plan", argv)
        self.assertIn("--decompose", argv)

    def test_resume_passes_answer_and_timeout(self):
        repo = make_repo({"a.txt": "x"})
        script = [{"cmd": "run", "exit": 0, "json": {"outcome": "green", "run_id": "r1"}}]
        with fake_adin(script) as calls:
            adin.resume("r1", "yes", repo, label="j/1", timeout_s=90)
            argv = calls()[0]
        self.assertEqual(argv[:5], ["run", "--resume", "r1", "--answer", "yes"])
        self.assertEqual(argv[argv.index("--timeout") + 1], "90s")
        self.assertEqual(argv[argv.index("--label") + 1], "j/1")

    def test_new_job_ids_differ(self):
        a, b = paths.new_job_id(), paths.new_job_id()
        self.assertNotEqual(a, b)
        for j in (a, b):
            self.assertRegex(j, r"^\d{8}-\d{6}-[0-9a-f]{4}$")


if __name__ == "__main__":
    unittest.main()
