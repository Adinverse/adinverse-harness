import json
import unittest
from pathlib import Path

from adinverse_harness import paths, plan as plan_mod, report
from tests.helpers import make_repo
from tests.test_cli import run_cli
from tests.test_job import JobCase, decompose, git, green_run, plan_entry, red_run
from tests.helpers import fake_adin

M = "src/m"
TYPE_SRC, TYPE_TEST = f"{M}/types/order.ts", f"{M}/types/order.test.ts"
SEC_SRC, SEC_TEST = f"{M}/sections/list.ts", f"{M}/sections/list.test.ts"
FINAL = f"test -f {TYPE_SRC} && test -f {SEC_SRC}"
# "tests" here are python scripts: green once the source they cover exists
HARNESS_JSON = {
    "test_cmd": "python3 {files}", "lint_cmd": "ls {files}", "lint_ext": [".ts", ".tsx"], "index_file": "index.ts",
    "layers": ["types", "section"],
    "layer_rules": [{"layer": "section", "contains": "/sections/"}, {"layer": "types", "contains": "/types/"}],
}


def test_body(src: str) -> str:
    return f"import os, sys\nsys.exit(0 if os.path.exists({src!r}) else 1)\n"  # fails until src exists


PLAN = f"""# Orders

### Task 1: Add the list section

**Files:**
- Create: `{SEC_SRC}`
- Test: `{SEC_TEST}`

- [ ] **Step 1: write it**

### Task 2: Add the order type

**Files:**
- Create: `{TYPE_SRC}`
- Test: `{TYPE_TEST}`

- [ ] **Step 1: define it**
"""


def plan_repo(extra: dict | None = None) -> tuple[Path, str]:
    repo = make_repo({".adin/harness.json": json.dumps(HARNESS_JSON),
                      ".gitignore": "__pycache__/\n", **(extra or {})})
    plan = repo.parent / (repo.name + "-plan.md")
    return repo, str(plan)


def add_test(run_id: str, path: str, src: str, **expect) -> dict:
    e = green_run(run_id, {path: test_body(src)})
    e["expect"] = {"kind": "add-test", "allow": [path], **expect}
    return e


def feature(run_id: str, path: str, **expect) -> dict:
    e = green_run(run_id, {path: "export {}\n"})
    e["expect"] = {"kind": "feature-chunk", **expect}
    return e


ROLE_OFF = "the role is off for tier t8"


ROLES = {"conventions": "convention-review", "code": "code-review", "flow": "flow-review"}


def review_entry(flag: str, findings: list | None, **expect) -> dict:
    """A reviewer's answer; findings None = the role is off for the tier (exit 4)."""
    if findings is None:
        return {"cmd": "review", "exit": 4, "raw": ROLE_OFF + "\n", "expect": {"present": [f"--{flag}"]}}
    return {"cmd": "review", "exit": 0, "expect": {"present": [f"--{flag}"], **expect},
            "json": {"role": ROLES[flag], "tier": "t16", "dropped": 0, "lint_findings": 0, "findings": findings}}


def finding(file: str, claim: str, rule_id: str = "i18n-1", line: int = 3) -> dict:
    return {"rule_id": rule_id, "file": file, "line": line, "severity": "important", "claim": claim,
            "evidence": "x"}


def reviews(conventions=None, code=None, flow=None) -> list[dict]:
    """One round of answers in the harness's order; None = that role is off."""
    return [review_entry("conventions", conventions), review_entry("code", code), review_entry("flow", flow)]


REVIEW_OK = reviews(conventions=[])
REVIEW_GONE = [{"cmd": "review", "exit": 2, "raw": "usage: adin: invalid choice: 'review'\n"}] * 3


class PlanJobCase(JobCase):
    def plan_job(self, script, plan_text=PLAN, extra=None, check=FINAL):
        repo, plan = plan_repo(extra)
        Path(plan).write_text(plan_text)
        return repo, self.run_job(script, repo, check=check, plan_file=plan)

    def full_script(self, review=REVIEW_OK):
        return [
            add_test("t1", TYPE_TEST, TYPE_SRC), feature("r1", TYPE_SRC, allow=[TYPE_SRC, f"{M}/types/index.ts"]),
            add_test("t2", SEC_TEST, SEC_SRC), feature("r2", SEC_SRC),
            *review,
        ]


class PlanFlowTests(PlanJobCase):
    def test_chunks_ordered_by_layer_with_test_first_and_allow(self):
        repo, res = self.plan_job(self.full_script())
        self.assertEqual(res.outcome, "green", res.note)
        # the plan lists the section first; layers put the type first
        self.assertEqual([c.goal for c in res.chunks], ["Add the order type", "Add the list section"])
        self.assertEqual([c.layer for c in res.chunks], ["types", "section"])
        argv = self.calls
        self.assertEqual([a[0] for a in argv], ["run"] * 4 + ["review"] * 3)
        t1, r1 = argv[0], argv[1]
        self.assertEqual(t1[1], "write the failing test for: Add the order type")
        self.assertEqual(t1[t1.index("--kind") + 1], "add-test")
        self.assertEqual(t1[t1.index("--check") + 1], f"python3 {TYPE_TEST}")
        self.assertNotIn("--hint", t1)  # the test file does not exist yet
        self.assertEqual(r1[r1.index("--kind") + 1], "feature-chunk")
        self.assertEqual([r1[i + 1] for i, a in enumerate(r1) if a == "--allow"],
                         [TYPE_SRC, f"{M}/types/index.ts"])
        self.assertEqual([r1[i + 1] for i, a in enumerate(r1) if a == "--hint"], [TYPE_TEST])
        self.assertIn("--baseline-red", r1)  # test-first just saw the test fail: the agent skips its baseline
        out = Path(r1[r1.index("--baseline-out") + 1])  # ...and gets that failing output to show the model
        self.assertTrue(out.is_file())
        self.assertEqual(r1[r1.index("--check") + 1],
                         plan_mod.at_once(f"python3 {TYPE_TEST}", f"ls {TYPE_SRC}"))
        # the failing test is committed before the code: test commit + chunk commit per chunk
        wt = Path(res.worktree)
        base = git(wt, "merge-base", "HEAD", "main").strip()
        subjects = git(wt, "log", "--format=%s", f"{base}..HEAD").split("\n")
        self.assertEqual([s for s in subjects if s][::-1][:2],
                         ["harness 1 test: Add the order type", "harness 1: Add the order type"])
        brief = (self.jdir / "chunks" / "1" / "brief.md").read_text()
        self.assertIn("define it", brief)

    def test_clean_review_passes_in_zero_rounds(self):
        _, res = self.plan_job(self.full_script())
        final = json.loads((self.jdir / "final.json").read_text())
        self.assertEqual((final["review"]["available"], final["review"]["passed"]), (True, True))
        self.assertEqual((final["review"]["rounds"], final["review"]["open"]), ([], []))
        reviewers = [c for c in self.calls if c[0] == "review"]
        self.assertEqual([c[1] for c in reviewers], ["--conventions", "--code", "--flow"])
        diff = Path(reviewers[0][reviewers[0].index("--diff") + 1])
        self.assertIn(TYPE_SRC, diff.read_text())
        self.assertIn("--json", reviewers[0])
        self.assertNotIn("--wait", reviewers[0])
        self.assertIn("review: passed", report.render_text(res))

    def test_review_unavailable_is_tolerated_and_warned(self):
        _, res = self.plan_job(self.full_script(REVIEW_GONE))
        self.assertEqual(res.outcome, "green", res.note)
        final = json.loads((self.jdir / "final.json").read_text())
        self.assertFalse(final["review"]["available"])
        self.assertEqual(final["review"]["findings"], [])
        self.assertIn("warning: review unavailable", report.render_text(res))

    def test_every_role_off_is_unavailable(self):
        _, res = self.plan_job(self.full_script(reviews()))
        self.assertEqual(res.outcome, "green", res.note)
        self.assertIn("no reviewer is on", res.review["note"])

    def test_chunk_without_test_file_skips_test_first(self):
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n"
        script = [feature("r1", TYPE_SRC, absent=["--hint"]), *REVIEW_OK]
        _, res = self.plan_job(script, plan, check=f"test -f {TYPE_SRC}")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([a[0] for a in self.calls], ["run"] + ["review"] * 3)
        self.assertEqual(report.to_dict(res)["chunks"][0]["test_first"], "skipped")
        self.assertIn("test-first skipped", report.render_text(res))
        # no test: the chunk's check is eslint only
        r1 = self.calls[0]
        self.assertEqual(r1[r1.index("--check") + 1], f"ls {TYPE_SRC}")
        self.assertNotIn("--baseline-red", r1)  # nothing was seen failing

    def test_json_only_task_uses_final_check_and_no_lint(self):
        plan = "### Task 1: Translate\n\n**Files:**\n- Modify: `src/locales/en.json`\n"
        script = [{**green_run("r1", {"src/locales/en.json": "{}\n"}),
                   "expect": {"kind": "feature-chunk", "allow": ["src/locales/en.json", "src/locales/index.ts"],
                              "check": "test -f src/locales/en.json"}}, *REVIEW_OK]
        _, res = self.plan_job(script, plan, check="test -f src/locales/en.json")
        self.assertEqual(res.outcome, "green", res.note)


class TestFirstTests(PlanJobCase):
    def test_agent_green_but_test_passes_is_red_twice(self):
        # the test file already passes: "green" from the agent proves nothing, harness inverts it
        extra = {TYPE_TEST: "import sys\nsys.exit(0)\n"}
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        script = [green_run("t1"), green_run("t2")]
        _, res = self.plan_job(script, plan, extra, check=f"test -f {TYPE_SRC}")
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(res.chunks[0].status, "gave_up")
        self.assertIn("test-first", res.note)
        self.assertIn("already passes", res.note)
        self.assertEqual(len(self.calls), 2)  # never reached the code executor, no review
        self.assertTrue((self.jdir / "chunks" / "1" / "test-first" / "2.json").exists())

    def test_existing_failing_test_skips_test_first(self):
        # the plan's test is already there and fails: no add-test run, straight to the code executor
        extra = {TYPE_TEST: "import sys\nsys.exit(1)\n"}
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        script = [feature("r1", TYPE_SRC, hint=[TYPE_TEST]), *REVIEW_OK]
        _, res = self.plan_job(script, plan, extra,
                               check=f"test -f {TYPE_SRC}")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(self.calls[0][self.calls[0].index("--kind") + 1], "feature-chunk")
        self.assertEqual(self.calls[0][self.calls[0].index("--hint") + 1], TYPE_TEST)
        tf = [a for a in res.chunks[0].attempts if a.get("kind") == "test_first"]
        self.assertEqual(tf[0]["why"], "the test already exists and fails")

    def test_job_baseline_counts_as_test_first_when_it_ran_the_same_check(self):
        # the job's check is the task's test command: its red baseline already showed the test failing
        extra = {TYPE_TEST: "import sys\nsys.exit(1)\n"}
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        script = [feature("r1", TYPE_SRC, hint=[TYPE_TEST]), *REVIEW_OK]
        _, res = self.plan_job(script, plan, extra, check=f"python3 {TYPE_TEST}")
        tf = [a for a in res.chunks[0].attempts if a.get("kind") == "test_first"]
        self.assertEqual(tf[0]["why"], "the test already exists and fails (job baseline)")
        self.assertIn("--baseline-red", self.calls[0])
        out = self.calls[0][self.calls[0].index("--baseline-out") + 1]
        self.assertTrue(out.endswith("baseline.out"))
        self.assertTrue(Path(out).is_file())

    def test_harness_json_protect_and_steps_reach_every_run(self):
        extra = {TYPE_TEST: "import sys\nsys.exit(1)\n",
                 ".adin/harness.json": json.dumps({**HARNESS_JSON, "protect": [TYPE_TEST], "steps": 60})}
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        _, res = self.plan_job([feature("r1", TYPE_SRC), *REVIEW_OK], plan, extra, check=f"test -f {TYPE_SRC}")
        self.assertEqual(res.outcome, "green", res.note)
        run = self.calls[0]
        self.assertEqual(run[run.index("--protect") + 1], TYPE_TEST)
        self.assertEqual(run[run.index("--steps") + 1], "60")
        self.assertNotIn("--protect", self.calls[1])  # review calls take no run options

    def test_agent_red_in_test_first_twice_gives_up(self):
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        _, res = self.plan_job([red_run("t1"), red_run("t2")], plan, check=f"test -f {TYPE_SRC}")
        self.assertEqual(res.outcome, "red")
        self.assertEqual(res.chunks[0].status, "gave_up")
        self.assertIn("test-first", res.note)


class RedTwiceTests(PlanJobCase):
    def test_chunk_red_twice_gives_up_when_the_split_finds_no_parts(self):
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        script = [
            add_test("t1", TYPE_TEST, TYPE_SRC),
            red_run("r1", check_detail="vitest: 1 failed"),
            plan_entry("do it differently"),
            red_run("r2"),
            decompose([{"goal": "all of it"}]),
        ]
        _, res = self.plan_job(script, plan, check=f"test -f {TYPE_SRC}")
        self.assertEqual((res.outcome, res.exit_code), ("red", 1))
        self.assertEqual(res.chunks[0].status, "gave_up")
        self.assertEqual([a[0] for a in self.calls], ["run", "run", "plan", "run", "plan"])  # one split try, no review
        self.assertEqual(len(res.chunks[0].runs()), 2)
        # the replan run keeps the plan chunk's kind and allow list
        last = self.calls[3]
        self.assertEqual(last[last.index("--kind") + 1], "feature-chunk")
        self.assertIn("--allow", last)
        self.assertIn("chunk 1 gave up", res.note)
        # the existing claude_fix path: a hand fix on the branch, then resume
        self.assertEqual(report.to_dict(res)["remaining"][0]["goal"], "Add the order type")

    def test_plan_chunk_red_twice_splits_and_children_keep_its_allow_list(self):
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        script = [
            add_test("t1", TYPE_TEST, TYPE_SRC),
            red_run("r1", check_detail="vitest: 1 failed"),
            plan_entry("do it differently"),
            red_run("r2"),
            decompose([{"goal": "the type"}, {"goal": "the export"}]),
            green_run("c1"),
            feature("c2", TYPE_SRC),
            *REVIEW_OK,
        ]
        _, res = self.plan_job(script, plan, check=f"test -f {TYPE_SRC}")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1.1", "1.2"])
        child_runs = [c for c in self.calls if c[0] == "run"][-2:]
        for run in child_runs:
            self.assertEqual(run[run.index("--kind") + 1], "feature-chunk")
            self.assertIn("--allow", run)
        self.assertEqual(len([c for c in self.calls if c[0] == "run"]), 5)  # t1, r1, r2, c1, c2: no second test-first

    def test_plan_chunk_that_thrashes_its_context_is_split_by_files_without_a_replan(self):
        srcs = [f"{M}/types/a.ts", f"{M}/types/b.ts", f"{M}/sections/c.ts", f"{M}/sections/d.ts"]
        plan = ("### Task 1: Add the order type\n\n**Files:**\n" + "".join(f"- Create: `{f}`\n" for f in srcs)
                + f"- Test: `{TYPE_TEST}`\n")
        script = [
            add_test("t1", TYPE_TEST, srcs[-1]),
            red_run("r1", check="context thrash: 6 rereads of files the context had closed"),
            feature("c1", srcs[0], allow=[srcs[0], srcs[1], f"{M}/types/index.ts"]),
            feature("c2", srcs[-1]),
            *REVIEW_OK,
        ]
        _, res = self.plan_job(script, plan, check=f"test -f {srcs[-1]}")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1.1", "1.2"])
        self.assertEqual([c[0] for c in self.calls][:4], ["run", "run", "run", "run"])  # no replan, no decompose

    def test_a_plan_chunk_too_big_for_one_context_is_split_before_any_run(self):
        srcs = [f"{M}/{d}/f{i}.ts" for d in ("types", "sections") for i in range(10)]
        plan = ("### Task 1: Add the order type\n\n**Files:**\n" + "".join(f"- Modify: `{f}`\n" for f in srcs)
                + f"- Test: `{TYPE_TEST}`\n")
        extra = {f: "export const x = 1\n" * 400 for f in srcs}  # ~1.8k tokens each
        new = f"{M}/types/order.ts"  # the test fails until the last part creates it
        script = ([add_test("t1", TYPE_TEST, new)] + [feature(f"c{i}", srcs[i]) for i in range(3)]
                  + [feature("c3", new)] + REVIEW_OK)
        _, res = self.plan_job(script, plan, extra=extra, check="true")
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([c.n for c in res.chunks], ["1.1", "1.2", "1.3", "1.4"])
        self.assertEqual([c[0] for c in self.calls][:5], ["run"] * 5)  # test-first, then the parts: no execute
        parent = json.loads((paths.job_dir(res.job_id) / "state.json").read_text())["parents"][0]
        self.assertTrue(parent["attempts"][-1]["outcome"].startswith("skipped: too big for one context (21 files"))

    def test_a_question_from_an_early_split_part_reaches_the_last_part(self):
        srcs = [f"{M}/types/a.ts", f"{M}/types/b.ts", f"{M}/sections/c.ts", f"{M}/sections/d.ts"]
        plan = ("### Task 1: Add the order type\n\n**Files:**\n" + "".join(f"- Create: `{f}`\n" for f in srcs)
                + f"- Test: `{TYPE_TEST}`\n")
        part1 = feature("c1", srcs[0])
        part1["json"]["question"] = "Does c.ts need a bulk-update branch?"
        script = [
            add_test("t1", TYPE_TEST, srcs[-1]),
            red_run("r1", check="context thrash: 6 rereads of files the context had closed"),
            part1,
            feature("c2", srcs[-1], brief_has=["part 1.1: Does c.ts need a bulk-update branch?"]),
            *REVIEW_OK,
        ]
        _, res = self.plan_job(script, plan, check=f"test -f {srcs[-1]}")
        self.assertEqual(res.outcome, "green", res.note)

    def test_hand_fix_after_red_twice_resumes(self):
        plan = f"### Task 1: Add the order type\n\n**Files:**\n- Create: `{TYPE_SRC}`\n- Test: `{TYPE_TEST}`\n"
        script = [add_test("t1", TYPE_TEST, TYPE_SRC), red_run("r1"), plan_entry("again"), red_run("r2"),
                  *REVIEW_OK]
        _, res = self.plan_job(script, plan, check=f"test -f {TYPE_SRC}")
        wt = Path(res.worktree)
        (wt / TYPE_SRC).parent.mkdir(parents=True, exist_ok=True)
        (wt / TYPE_SRC).write_text("export {}\n")
        git(wt, "add", "-A")
        git(wt, "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "hand fix")
        res = self.resume(res.job_id)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual(res.chunks[0].status, "fixed_by_hand")
        rows = [r for r in self.dataset_rows if r["kind"] == "claude_fix"]
        self.assertEqual(len(rows), 1)


class CliPlanTests(unittest.TestCase):
    def test_missing_plan_file_is_a_usage_error(self):
        repo = make_repo({"a": "1"})
        code, _, err = run_cli("run", "x", "--check", "true", "--repo", str(repo), "--plan", "/no/such.md")
        self.assertEqual(code, 4)
        self.assertIn("cannot read plan file", err)

    def test_plan_without_tasks_is_a_usage_error(self):
        repo = make_repo({"a": "1"})
        plan = repo / "p.md"
        plan.write_text("nothing here\n")
        code, _, err = run_cli("run", "x", "--check", "true", "--repo", str(repo), "--plan", str(plan))
        self.assertEqual(code, 4)
        self.assertIn("no tasks", err)

    def test_plan_run_via_cli_json_has_review(self):
        repo, plan = plan_repo()
        Path(plan).write_text(PLAN)
        script = [add_test("t1", TYPE_TEST, TYPE_SRC), feature("r1", TYPE_SRC),
                  add_test("t2", SEC_TEST, SEC_SRC), feature("r2", SEC_SRC), *REVIEW_OK]
        with fake_adin(script):
            code, out, _ = run_cli("run", "orders", "--check", FINAL, "--repo", str(repo),
                                   "--plan", plan, "--json")
        data = json.loads(out)
        self.assertEqual((code, data["outcome"]), (0, "green"))
        self.assertTrue(data["review"]["passed"])
        self.assertEqual([c["test_first"] for c in data["chunks"]], ["failing", "failing"])


if __name__ == "__main__":
    unittest.main()


class SpecStageTests(PlanJobCase):
    """--spec: one read-only spec step per plan task before any code (rules, conventions, then patterns); its plan
    and decisions go into the brief of every code run of that task, and its decisions into the job report."""

    def test_spec_runs_after_test_first_and_reaches_the_brief(self):
        dec = [{"decision": "Copy the status field", "basis": "pattern", "from": "status.tsx"}]
        spec = {"cmd": "plan", "exit": 0, "expect": {"present": ["--steps", "12"]},
                "json": {"run_id": "s1", "outcome": "planned", "plan": "Use the status field pattern.",
                         "decisions": dec}}
        spec2 = dict(spec, json=dict(spec["json"], run_id="s2"))
        script = [add_test("t1", TYPE_TEST, TYPE_SRC), spec, feature("r1", TYPE_SRC, allow=[TYPE_SRC, f"{M}/types/index.ts"]),
                  add_test("t2", SEC_TEST, SEC_SRC), spec2, feature("r2", SEC_SRC), *REVIEW_OK]
        repo, plan = plan_repo()
        Path(plan).write_text(PLAN)
        res = self.run_job(script, repo, check=FINAL, plan_file=plan, spec=True)
        self.assertEqual(res.outcome, "green", res.note)
        self.assertEqual([a[0] for a in self.calls][:3], ["run", "plan", "run"])
        self.assertIn("spec", self.calls[1][self.calls[1].index("--label") + 1])
        brief = (self.jdir / "chunks" / "1" / "brief.md").read_text()
        self.assertIn("# Spec", brief)
        self.assertIn("Use the status field pattern.", brief)
        self.assertEqual(res.decisions[0]["decision"], "Copy the status field")
        self.assertIn("decided: Copy the status field (pattern: status.tsx)", report.render_text(res))

    def test_without_spec_flag_no_spec_step(self):
        repo, res = self.plan_job(self.full_script())
        self.assertNotIn("plan", [a[0] for a in self.calls])
