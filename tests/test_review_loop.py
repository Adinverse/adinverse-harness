import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from adinverse_harness import job, report
from tests.test_job import git, green_run, red_run
from tests.test_plan_job import (FINAL, HARNESS_JSON, SEC_SRC, SEC_TEST, TYPE_SRC, TYPE_TEST, PlanJobCase,
                                 add_test, feature, finding, plan_repo, reviews, test_body)

CLEAN = reviews(conventions=[])
BAD = "bad.txt"


def base() -> list[dict]:
    return [add_test("t1", TYPE_TEST, TYPE_SRC), feature("r1", TYPE_SRC),
            add_test("t2", SEC_TEST, SEC_SRC), feature("r2", SEC_SRC)]


def fix(run_id: str, kind: str, allow: list[str], write: dict | None = None, **expect) -> dict:
    e = green_run(run_id, write)
    e["expect"] = {"kind": kind, "allow": allow, **expect}
    return e


def notes(n: int) -> dict:
    return {"cmd": "notes", "exit": 0, "json": {"added": n}}


class LoopCase(PlanJobCase):
    def loop(self, script, config: dict | None = None, check=FINAL):
        extra = {".adin/harness.json": json.dumps({**HARNESS_JSON, **(config or {})})}
        return self.plan_job(base() + script, extra=extra, check=check)

    def review(self, res) -> dict:
        return json.loads((self.jdir / "final.json").read_text())["review"]


class RoutingTests(LoopCase):
    def test_findings_go_to_code_or_unit_test_executor_and_become_lessons(self):
        conv = [finding(SEC_SRC, "hard-coded string", "i18n-1")]
        code = [finding(SEC_TEST, "assertion checks nothing", "test-1", line=2)]
        flow = [finding(TYPE_SRC, "AC 2 not covered", "flow-1")]
        script = [
            *reviews(conv, code, flow),
            fix("c1", "fix", [SEC_SRC], {SEC_SRC: "export const t = 1\n"}, absent=["--hint"]),
            fix("u1", "add-test", [SEC_TEST], {SEC_TEST: test_body(SEC_SRC) + "# stronger\n"},
                hint=[SEC_TEST]),
            *reviews(conventions=[], code=[], flow=[finding(TYPE_SRC, "AC 2 not covered", "flow-1")]),
            notes(2),
        ]
        _, res = self.loop(script)
        self.assertEqual(res.outcome, "green", res.note)
        rv = self.review(res)
        self.assertTrue(rv["passed"])
        self.assertEqual(rv["open"], [])
        (rnd,) = rv["rounds"]
        self.assertEqual((rnd["n"], rnd["routed"], rnd["outcome"]), (1, {"code": 1, "unit-test": 1}, "fixed"))
        self.assertEqual([f["fate"] for f in rnd["findings"]], ["fixed", "fixed"])
        # flow findings are reported but never routed
        self.assertEqual([f["role"] for f in rv["findings"]], ["flow"])
        self.assertEqual(rv["findings"][0]["rule_id"], "flow-1")
        kinds = [(c[0], c[c.index("--kind") + 1] if "--kind" in c else "") for c in self.calls[4:]]
        self.assertEqual(kinds[:2], [("review", ""), ("review", "")])
        self.assertEqual([k for k in kinds if k[0] == "run"], [("run", "fix"), ("run", "add-test")])
        lesson_call = self.calls[-1]
        self.assertEqual(lesson_call[:2], ["notes", "add"])
        self.assertEqual(lesson_call[2:4], ["i18n-1: hard-coded string", "test-1: assertion checks nothing"])
        self.assertEqual(lesson_call[lesson_call.index("--run-id") + 1], res.job_id)
        wt = Path(res.worktree)
        subjects = git(wt, "log", "--format=%s").split("\n")
        self.assertIn("harness review 1: code", subjects)
        self.assertIn("harness review 1: unit-test", subjects)
        text = report.render_text(res)
        self.assertIn("review: passed after 1 round (+1 advisory flow)", text)
        self.assertIn("round 1: 2 routed (code 1, unit-test 1) -> fixed", text)

    def test_finding_about_missing_tests_goes_to_the_unit_test_executor(self):
        conv = [finding(SEC_SRC, "missing tests for the empty list", "t-1")]
        script = [
            *reviews(conv), fix("u1", "add-test", [SEC_TEST], {SEC_TEST: test_body(SEC_SRC) + "# more\n"}),
            *CLEAN, notes(1),
        ]
        _, res = self.loop(script)
        self.assertTrue(self.review(res)["passed"])
        self.assertEqual(self.review(res)["rounds"][0]["routed"], {"code": 0, "unit-test": 1})

    def test_flow_findings_alone_start_no_round(self):
        script = reviews(conventions=[], code=[], flow=[finding(TYPE_SRC, "AC 1 missing", "flow-1")])
        _, res = self.loop(script)
        rv = self.review(res)
        self.assertEqual((rv["passed"], rv["rounds"]), (True, []))
        self.assertEqual([c[0] for c in self.calls[4:]], ["review"] * 3)
        self.assertIn("flow", report.render_text(res))


class RoundTests(LoopCase):
    def persistent(self, n: int) -> list[dict]:
        """n rounds in which the finding never goes away."""
        conv = lambda: [finding(SEC_SRC, "hard-coded string", "i18n-1")]
        script = [*reviews(conv())]
        for k in range(1, n + 1):
            script += [fix(f"c{k}", "fix", [SEC_SRC], {SEC_SRC: f"export const t = {k}\n"},
                           brief_has=["hard-coded string"] + (["Earlier review rounds", "still open"] if k > 1 else [])),
                       *reviews(conv())]
        return script

    def test_default_cap_is_three_rounds_and_findings_stay_open(self):
        _, res = self.loop(self.persistent(3))
        self.assertEqual(res.outcome, "green", res.note)
        rv = self.review(res)
        self.assertEqual([r["n"] for r in rv["rounds"]], [1, 2, 3])
        self.assertFalse(rv["passed"])
        self.assertEqual([f["rule_id"] for f in rv["open"]], ["i18n-1"])
        self.assertEqual(len([c for c in self.calls if c[0] == "run"]), 4 + 3)
        self.assertEqual(len([c for c in self.calls if c[0] == "notes"]), 0)
        self.assertIn("1 important finding still open after 3 rounds", report.render_text(res))

    def test_configured_cap(self):
        _, res = self.loop(self.persistent(1), {"review_rounds": 1})
        self.assertEqual(len(self.review(res)["rounds"]), 1)

    def test_cap_is_clamped_to_one_to_five(self):
        def cap(value):
            repo, _ = plan_repo({".adin/harness.json": json.dumps({"review_rounds": value})})
            return job._review_rounds(SimpleNamespace(ws=SimpleNamespace(source=repo)))
        self.assertEqual([cap(0), cap(-4), cap(2), cap(99), cap("x"), cap(True)], [1, 1, 2, 5, 3, 3])
        repo, _ = plan_repo()
        self.assertEqual(job._review_rounds(SimpleNamespace(ws=SimpleNamespace(source=repo))), 3)

    def test_round_that_turns_the_final_check_red_is_rolled_back(self):
        conv = [finding(SEC_SRC, "hard-coded string", "i18n-1")]
        script = [*reviews(conv), fix("c1", "fix", [SEC_SRC], {BAD: "x\n"})]
        _, res = self.loop(script, check=f"{FINAL} && ! test -f {BAD}")
        self.assertEqual(res.outcome, "green", res.note)
        rv = self.review(res)
        self.assertEqual([r["outcome"] for r in rv["rounds"]], ["rolled_back"])
        self.assertFalse(rv["passed"])
        self.assertEqual(len(rv["open"]), 1)
        self.assertEqual(rv["rounds"][0]["findings"][0]["fate"], "rolled back")
        wt = Path(res.worktree)
        self.assertFalse((wt / BAD).exists())
        self.assertNotIn("harness review", git(wt, "log", "--format=%s"))
        self.assertEqual(len(self.calls), 4 + 3 + 1)  # no re-review, no lessons

    def test_round_without_change_ends_the_loop(self):
        conv = [finding(SEC_SRC, "hard-coded string", "i18n-1")]
        script = [*reviews(conv), green_run("c1")]
        _, res = self.loop(script)
        rv = self.review(res)
        self.assertEqual(([r["outcome"] for r in rv["rounds"]], rv["passed"]), (["no_change"], False))
        self.assertEqual(res.outcome, "green")

    def test_executor_red_ends_the_loop_with_findings_open(self):
        conv = [finding(SEC_SRC, "hard-coded string", "i18n-1")]
        _, res = self.loop([*reviews(conv), red_run("c1")])
        rv = self.review(res)
        self.assertEqual(([r["outcome"] for r in rv["rounds"]], len(rv["open"])), (["red"], 1))
        self.assertEqual(res.outcome, "green")

    def test_re_review_unavailable_keeps_the_job_green(self):
        conv = [finding(SEC_SRC, "hard-coded string", "i18n-1")]
        script = [*reviews(conv), fix("c1", "fix", [SEC_SRC], {SEC_SRC: "export const t = 1\n"})]
        _, res = self.loop(script)  # the script ends: every re-review call fails
        rv = self.review(res)
        self.assertEqual(res.outcome, "green")
        self.assertEqual(rv["rounds"][0]["outcome"], "fixed, re-review unavailable")


if __name__ == "__main__":
    unittest.main()
