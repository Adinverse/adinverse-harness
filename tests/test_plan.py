import unittest
from pathlib import Path

from adinverse_harness import plan

SUPERPOWERS = """# Orders Implementation Plan

**Goal:** list orders

### Task 1: Add the order section

**Files:**
- Create: `src/orders/sections/order-list.tsx`
- Modify: `src/orders/index.ts:10-20`
- Test: `src/orders/sections/order-list.test.tsx`

- [ ] **Step 1: Write the failing test**
- [ ] **Step 2: Implement**

### Task 2: Add the Order type

**Files:**
- Create: `src/orders/types/order.ts`

```
### Task 99: not a heading
```

- [ ] **Step 1: Define it**

### Task 3: Order mapper

**Files:**
- Create: `src/orders/utils/map-order.ts`
- Test: `src/orders/utils/map-order.test.ts`
"""

CFG = {
    "layers": ["types", "testid", "mapper", "api-hook", "schema", "form", "section", "i18n"],
    "layer_rules": [
        {"layer": "i18n", "contains": "/locales/"},
        {"layer": "section", "contains": "/sections/"},
        {"layer": "api-hook", "contains": "/api-hooks/"},
        {"layer": "types", "contains": "/types/"},
        {"layer": "testid", "name_contains": "testid"},
        {"layer": "schema", "contains": "schema"},
        {"layer": "form", "contains": "/forms/"},
        {"layer": "form", "name_contains": "form"},
        {"layer": "mapper", "contains": "/utils/"},
        {"layer": "mapper", "contains": "mapper"},
    ],
    "test_cmd": "runtest --dir app {files} --workers=1",
    "lint_cmd": "lintit {files} --quiet",
    "lint_ext": [".ts", ".tsx"],
    "index_file": "index.ts",
}

FALLBACK = """# Plan

## Overview

Some prose, no files.

## Add API hook

- Create: `src/modules/o/api-hooks/use-orders.ts`
- [ ] write it

## Translate

- Modify: `src/locales/en.json`, `src/locales/id.json`
"""


class ParseCase(unittest.TestCase):
    def test_superpowers_tasks(self):
        tasks = plan.parse(SUPERPOWERS)
        self.assertEqual([t.n for t in tasks], ["1", "2", "3"])
        self.assertEqual(tasks[0].title, "Add the order section")
        self.assertEqual(tasks[0].create, ["src/orders/sections/order-list.tsx"])
        self.assertEqual(tasks[0].modify, ["src/orders/index.ts"])
        self.assertEqual(tasks[0].test, ["src/orders/sections/order-list.test.tsx"])
        self.assertEqual(tasks[0].steps, ["**Step 1: Write the failing test**", "**Step 2: Implement**"])
        self.assertEqual(tasks[1].test, [])  # the fenced fake heading did not split task 2
        self.assertIn("Define it", tasks[1].steps[0])

    def test_fallback_to_h2_headings_skips_prose(self):
        tasks = plan.parse(FALLBACK)
        self.assertEqual([t.title for t in tasks], ["Add API hook", "Translate"])
        self.assertEqual(tasks[1].modify, ["src/locales/en.json", "src/locales/id.json"])

    def test_no_headings_no_tasks(self):
        self.assertEqual(plan.parse("just text\n"), [])


class LayerCase(unittest.TestCase):
    def test_layer_mapping(self):
        m = "src/orders/"
        cases = {
            m + "types/order.ts": "types",
            m + "utils/map-order.ts": "mapper",
            m + "api-hooks/use-orders.ts": "api-hook",
            m + "utils/order-schema.ts": "schema",
            m + "forms/order-form.tsx": "form",
            m + "components/order-form-fields.tsx": "form",
            m + "sections/order-list.tsx": "section",
            "src/locales/en.json": "i18n",
            m + "constants/order-testids.ts": "testid",
            m + "components/thing.tsx": None,
        }
        for path, want in cases.items():
            self.assertEqual(plan.layer_of(path, CFG), want, path)

    def test_no_config_no_layers(self):
        self.assertIsNone(plan.layer_of("src/orders/types/order.ts"))
        t = plan.Task("1", "x", create=["a/types/t.ts"])
        self.assertEqual(plan.task_layer(t), plan.OTHER)
        tasks = [plan.Task(n, f"t{n}", create=[f]) for n, f in (("1", "a/sections/s.tsx"), ("2", "a/types/t.ts"))]
        self.assertEqual([t.n for t in plan.order(tasks)], ["1", "2"])  # plan order

    def test_bad_rules_are_ignored(self):
        cfg = {"layers": ["x"], "layer_rules": ["nope", {"layer": "x"}, {"contains": "a"}, {"layer": "x", "contains": "/a/"}]}
        self.assertEqual(plan.layer_of("q/a/f.ts", cfg), "x")

    def test_task_takes_earliest_layer(self):
        t = plan.Task("1", "x", create=["a/sections/s.tsx"], modify=["a/types/t.ts", "a/locales/en.json"])
        self.assertEqual(plan.task_layer(t, CFG), "types")

    def test_tests_do_not_decide_the_layer(self):
        t = plan.Task("1", "x", create=["a/sections/s.tsx"], test=["a/types/x.test.ts"])
        self.assertEqual(plan.task_layer(t, CFG), "section")

    def test_order_by_layer_keeps_plan_order_inside(self):
        files = {
            "1": "a/locales/en.json", "2": "a/sections/s.tsx", "3": "a/forms/f.tsx",
            "4": "a/api-hooks/h.ts", "5": "a/types/t.ts", "6": "a/utils/m.ts",
            "7": "a/types/u.ts", "8": "a/utils/x-schema.ts", "9": "a/components/other.tsx",
        }
        tasks = [plan.Task(n, f"t{n}", create=[f]) for n, f in files.items()]
        self.assertEqual([t.n for t in plan.order(tasks, CFG)],
                         ["5", "7", "6", "4", "8", "3", "2", "1", "9"])


class BuildCase(unittest.TestCase):
    def test_chunk_fields(self):
        t = plan.Task("2", "Add form", create=["a/forms/order-form.tsx", "a/forms/order-form.test.tsx"],
                      modify=["a/forms/index.ts"], test=["a/forms/order-form.test.tsx"], body="do it")
        [c] = plan.build_chunks([t], "FINAL", CFG)
        self.assertEqual(c.kind, "feature-chunk")
        self.assertEqual(c.allow, ["a/forms/order-form.tsx", "a/forms/index.ts"])
        self.assertEqual(c.tests, ["a/forms/order-form.test.tsx"])
        test = "runtest --dir app ../a/forms/order-form.test.tsx --workers=1"
        self.assertEqual(c.check, plan.at_once(test, "lintit a/forms/order-form.tsx a/forms/index.ts --quiet"))
        self.assertEqual(c.test_check, test)
        self.assertTrue(c.keep_green)
        self.assertEqual((c.layer, c.body), ("form", "do it"))

    def test_allow_adds_dir_index(self):
        t = plan.Task("1", "x", create=["a/types/order.ts"])
        [c] = plan.build_chunks([t], "FINAL", CFG)
        self.assertEqual(c.allow, ["a/types/order.ts", "a/types/index.ts"])
        [c] = plan.build_chunks([t], "FINAL", {})  # no index_file: no index
        self.assertEqual(c.allow, ["a/types/order.ts"])

    def test_json_only_task_has_no_lint_and_falls_back_to_final_check(self):
        t = plan.Task("1", "x", modify=["a/locales/en.json"])
        [c] = plan.build_chunks([t], "FINAL", CFG)
        self.assertEqual(c.check, "FINAL")
        self.assertEqual(c.tests, [])

    def test_no_config_no_commands_the_final_check_decides(self):
        t = plan.Task("1", "x", create=["a/types/o.ts"], test=["a/types/o.test.ts"])
        [c] = plan.build_chunks([t], "FINAL")
        self.assertEqual((c.check, c.test_check, c.tests), ("FINAL", "", ["a/types/o.test.ts"]))
        self.assertEqual(c.allow, ["a/types/o.ts"])

    def test_lint_only_config_checks_source_without_tests(self):
        t = plan.Task("1", "x", create=["a/types/o.ts"], test=["a/types/o.test.ts"])
        [c] = plan.build_chunks([t], "F", {"lint_cmd": "lintit {files}"})
        self.assertEqual((c.check, c.test_check), ("lintit a/types/o.ts", ""))

    def test_config_overrides_commands(self):
        t = plan.Task("1", "x", create=["a/types/o.ts"], test=["a/types/o.test.ts"])
        [c] = plan.build_chunks([t], "F", {"test_cmd": "npm test -- {files}", "lint_cmd": "npx lint {files}"})
        self.assertEqual(c.check, plan.at_once("npm test -- a/types/o.test.ts", "npx lint a/types/o.ts"))

    def test_lint_ext_limits_the_linted_files(self):
        t = plan.Task("1", "x", create=["a/types/o.ts", "a/data.json"])
        [c] = plan.build_chunks([t], "F", {"lint_cmd": "lintit {files}", "lint_ext": [".ts"]})
        self.assertEqual(c.check, "lintit a/types/o.ts")
        [c] = plan.build_chunks([t], "F", {"lint_cmd": "lintit {files}"})  # no lint_ext: every source file
        self.assertEqual(c.check, "lintit a/types/o.ts a/data.json")

    def test_load_config_reads_the_repo_dir(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(plan.load_config(Path(d)), {})
            (Path(d) / ".adin").mkdir()
            (Path(d) / ".adin" / "harness.json").write_text(json.dumps(CFG))
            self.assertEqual(plan.load_config(Path(d))["layers"], CFG["layers"])
            (Path(d) / ".adin" / "harness.json").write_text("[1]")
            self.assertEqual(plan.load_config(Path(d)), {})

    def test_split_by_files_groups_folders_and_only_the_last_part_keeps_the_tests(self):
        m = "a/dialogs"
        files = [f"{m}/phase.tsx", f"{m}/step.tsx", f"{m}/task.tsx", f"{m}/field.tsx", f"{m}/unified.tsx",
                 "a/fields/phase.tsx", "a/fields/step.tsx", "a/hooks/use-x.ts", "a/locales/en.json"]
        t = plan.Task("1", "Bulk edit", modify=files, test=[f"{m}/__tests__/bulk.test.tsx"])
        [c] = plan.build_chunks([t], "FINAL", {"lint_cmd": "lint {files}"})
        parts = plan.split_by_files(c, {"lint_cmd": "lint {files}"}, 4)
        self.assertEqual([p.n for p in parts], ["1.1", "1.2", "1.3", "1.4"])
        self.assertEqual(sorted(f for p in parts for f in p.files), sorted(files))  # every file, once
        self.assertTrue(all(len(p.files) <= 4 for p in parts))
        for p in parts[:-1]:
            self.assertTrue(p.check.startswith("lint ") or p.check == "true")
            self.assertEqual(p.allow[:len(p.files)], p.files)
            self.assertIn("in no other file", p.goal)
        self.assertEqual((parts[-1].check, parts[-1].allow), (c.check, c.allow))
        self.assertEqual([p.may_skip for p in parts], [True, True, True, False])  # the last part must make the tests pass
        self.assertTrue(all(p.kind == "feature-chunk" and p.tests == c.tests and p.keep_green for p in parts))

    def test_split_by_files_keeps_files_that_import_one_another_in_one_part(self):
        import tempfile
        m, r = "a/dialogs", "a/fields"
        files = [f"{m}/phase.tsx", f"{m}/step.tsx", f"{m}/task.tsx", f"{r}/phase-field.tsx", f"{r}/step-field.tsx",
                 f"{r}/task-field.tsx"]
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for f in files:
                (root / f).parent.mkdir(parents=True, exist_ok=True)
                (root / f).write_text("export {}\n")
            for kind in ("phase", "step", "task"):  # each dialog renders its field component
                (root / f"{m}/{kind}.tsx").write_text(f"import {{ F }} from '@/a/fields/{kind}-field'\n")
            t = plan.Task("1", "Bulk edit", modify=files, test=[f"{m}/__tests__/bulk.test.tsx"])
            [c] = plan.build_chunks([t], "FINAL", {"lint_cmd": "lint {files}"})
            parts = plan.split_by_files(c, {"lint_cmd": "lint {files}"}, 4, root)
        self.assertEqual([sorted(p.files) for p in parts],
                         [sorted([f"{m}/{k}.tsx", f"{r}/{k}-field.tsx"]) for k in ("phase", "step", "task")])

    def test_split_by_files_ends_with_the_files_the_tests_import(self):
        import tempfile
        m = "a/forms"
        files = [f"{m}/one.tsx", f"{m}/two.tsx", "a/lib/x.tsx", "a/lib/y.tsx", "a/lib/z.tsx", "a/lib/w.tsx"]
        test = f"{m}/__tests__/forms.test.tsx"
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for f in files + [test]:
                (root / f).parent.mkdir(parents=True, exist_ok=True)
                (root / f).write_text("export {}\n")
            (root / test).write_text("import { P } from '../one'\nimport { S } from '../two'\n")
            t = plan.Task("1", "Edit", modify=files, test=[test])
            [c] = plan.build_chunks([t], "FINAL", {"lint_cmd": "lint {files}"})
            parts = plan.split_by_files(c, {"lint_cmd": "lint {files}"}, 4, root)
        self.assertEqual(sorted(parts[-1].files), [f"{m}/one.tsx", f"{m}/two.tsx"])
        self.assertEqual((parts[-1].check, parts[-1].allow), (c.check, c.allow))

    def test_split_by_files_needs_four_source_files(self):
        t = plan.Task("1", "x", create=["a/x.ts", "b/y.ts", "c/z.ts"])
        [c] = plan.build_chunks([t], "F")
        self.assertEqual(plan.split_by_files(c), [])

    def test_at_once_fails_when_either_fails_and_prints_both(self):
        import subprocess
        for test, lint, rc in (("echo T", "echo L", 0), ("echo T; exit 1", "echo L", 1), ("echo T", "echo L; exit 3", 1)):
            r = subprocess.run(["bash", "-o", "pipefail", "-c", plan.at_once(test, lint)], capture_output=True, text=True)
            self.assertEqual((r.returncode != 0, r.stdout), (bool(rc), "L\nT\n"), (test, lint))


if __name__ == "__main__":
    unittest.main()
