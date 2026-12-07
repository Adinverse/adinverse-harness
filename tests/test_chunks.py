import unittest

from adinverse_harness import chunks
from adinverse_harness.chunks import BadDecomposition, Chunk


class ChunkTests(unittest.TestCase):
    def test_validate_fills_check_and_numbers(self):
        raw = [
            {"goal": "add parser", "files": ["a.py", 3, None], "needs_thinking": True},
            {"goal": "  wire CLI  ", "check": " pytest -q ", "depends_on": [1]},
        ]
        out = chunks.validate(raw, "final check")
        self.assertEqual([c.n for c in out], ["1", "2"])
        self.assertEqual(out[0].check, "final check")
        self.assertEqual(out[0].files, ["a.py"])
        self.assertTrue(out[0].needs_thinking)
        self.assertFalse(out[0].keep_green)
        self.assertEqual(out[0].status, "pending")
        self.assertEqual(out[0].attempts, [])
        self.assertEqual(out[1].goal, "wire CLI")
        self.assertEqual(out[1].check, "pytest -q")
        self.assertEqual(out[1].depends_on, ["1"])

    def test_validate_drops_junk_and_caps_at_12(self):
        valid = [{"goal": f"step {i}"} for i in range(14)]
        raw = [None, "x", {"goal": ""}] + valid
        out = chunks.validate(raw, "fc")
        self.assertEqual(len(out), 12)
        self.assertEqual([c.n for c in out], [str(i) for i in range(1, 13)])
        self.assertEqual(out[0].goal, "step 0")

    def test_validate_prefix_for_split(self):
        out = chunks.validate([{"goal": "a"}, {"goal": "b"}], "fc", prefix="2.")
        self.assertEqual([c.n for c in out], ["2.1", "2.2"])

    def test_validate_empty_raises(self):
        with self.assertRaises(BadDecomposition):
            chunks.validate([None, {"goal": " "}, "x"], "fc")

    def test_roundtrip_dict(self):
        c = Chunk(n="2.1", goal="g", check="c", files=["f.py"], needs_thinking=True,
                  keep_green=True, depends_on=["1"], status="red",
                  attempts=[{"kind": "execute", "run_id": "r1", "exit_code": 1,
                             "outcome": "red"}], check_replaced=True)
        self.assertEqual(Chunk.from_dict(c.to_dict()), c)

    def test_depends_on_remapped_after_junk_dropped(self):
        raw = [
            {"goal": "a"},
            "junk",
            {"goal": "b", "depends_on": [1, 2, 3, 0, -1, "x", True, 2.0]},
        ]
        out = chunks.validate(raw, "fc")
        self.assertEqual([c.n for c in out], ["1", "2"])
        self.assertEqual(out[1].depends_on, ["1"])

    def test_forward_and_self_refs_dropped(self):
        raw = [{"goal": "a", "depends_on": [1, 2]}, {"goal": "b", "depends_on": [2]}]
        out = chunks.validate(raw, "fc")
        self.assertEqual(out[0].depends_on, [])
        self.assertEqual(out[1].depends_on, [])

    def test_bad_types_are_coerced(self):
        raw = [{"goal": 5, "check": 7}, {"goal": "ok", "check": None,
                                         "needs_thinking": "yes", "keep_green": 1,
                                         "files": "a.py"}]
        out = chunks.validate(raw, "fc")
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].goal, "ok")
        self.assertEqual(out[0].check, "fc")
        self.assertFalse(out[0].needs_thinking)
        self.assertFalse(out[0].keep_green)
        self.assertEqual(out[0].files, [])

    def test_whole_task_fallback(self):
        out = chunks.whole_task("do everything", "run all tests")
        self.assertEqual(len(out), 1)
        c = out[0]
        self.assertEqual(c.n, "1")
        self.assertEqual(c.goal, "do everything")
        self.assertEqual(c.check, "run all tests")
        self.assertTrue(c.needs_thinking)
        self.assertFalse(c.keep_green)


if __name__ == "__main__":
    unittest.main()


class ChunkStepsTests(unittest.TestCase):
    def test_small_chunk_keeps_the_base_budget(self):
        from adinverse_harness.job import chunk_steps
        self.assertEqual(chunk_steps(60, Chunk("1", "g", "vitest run a.test.ts", files=["a.ts"])), 60)

    def test_budget_grows_with_files_and_tests(self):
        from adinverse_harness.job import chunk_steps
        c = Chunk("1", "g", "vitest run x", files=["a.ts", "b.ts", "c.ts"], allow=["index.ts"], tests=["a.test.ts", "b.test.ts"])
        self.assertEqual(chunk_steps(60, c), 60 + 10 * 3)  # 5 units, 2 free

    def test_tests_in_the_check_count_when_none_are_listed(self):
        from adinverse_harness.job import chunk_steps
        c = Chunk("1", "g", "vitest run src/a.test.tsx src/b.test.tsx src/c.spec.ts", files=["a.tsx"])
        self.assertEqual(chunk_steps(60, c), 80)

    def test_budget_is_capped(self):
        from adinverse_harness.job import chunk_steps
        c = Chunk("1", "g", "x", files=[f"f{i}.ts" for i in range(30)])
        self.assertEqual(chunk_steps(60, c), 120)
