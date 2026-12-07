# Review loop: reviewer findings go back to the executors

Short design (small change).

## Intent

Without a loop, a plan job ends with one convention review whose findings are only reported. The local roles should
work more on their own: code a reviewer does not accept goes back to the code executor or the unit-test executor, and
the feedback is remembered so it improves over time.

## Goals

- After a green final check, run every reviewer that is on for the tier (`tiers.toml` `roles_on`: t16 conventions +
  code + flow, t12 conventions, t8 none).
- Route each `important` finding of the conventions and code reviewers back to an executor, re-check, re-review.
- Remember the feedback: within the job (each round's brief carries the earlier rounds) and across jobs (fixed
  findings become per-repo lessons that every `adin` run reads).

## Non-goals and anti-goals

- Flow review stays advisory: reported, never routed back.
- A review fix must never leave the job red: a fix that turns the final check red is rolled back.
- No endless loop: a round cap, and a round that changes nothing ends the loop.

## Design

- **Rounds:** `review_rounds` in `harness.json`, default 3, clamped to 1..5.
- **Routing:** a finding on a test file (`is_test_file`) or whose message is about missing or weak tests goes to the
  unit-test executor (`adin run --kind add-test --allow <that test file or its __tests__ dir>`); every other
  finding goes to the code executor (`--kind fix --allow <the finding's files>`). Findings are grouped per executor,
  one run per group per round. The check is the job's final check; the brief lists the findings (file, line, rule_id,
  message) plus the findings of earlier rounds and what happened to them.
- **After each round:** run the final check. Red: roll back that round's commits and stop (findings stay open).
  Green: commit (`harness review N: ...`), then review again, over the diff since the round started (only new lines).
- **End:** no `important` findings left means `review.passed = true`. Otherwise the job stays green with
  `review.passed = false` and the open findings listed for the caller.
- **Memory:** a finding that was open in round N and gone in round N+1 is written with `memory.append_lessons` as
  "<rule_id>: <message, trimmed>". Duplicates are skipped by that function already.
- **Record:** `final.json` `review` gets `rounds: [{n, findings, routed: {code, unit-test}, outcome}]`, `passed`,
  `open`. The report prints one line per round.
- **Unavailable reviewer:** a warning and the loop is skipped; the job stays green.

## Left to the builder

Exact brief wording, how "about tests" is detected (keywords), and how rollback reuses the existing commit helpers.
