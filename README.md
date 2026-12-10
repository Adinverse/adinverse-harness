# adinverse-harness

`adin-harness` splits a big coding task into chunks and runs each one through the `adin` CLI, talking to it only via subprocess and `--json`. Standard library only, Python 3.12.

Install: `ln -s "$PWD/adin-harness" ~/.local/bin/adin-harness`

## Commands

- `adin-harness run "<task>" --check CMD [--brief TEXT|@file] [--repo .] [--wait 30m] [--timeout 2h] [--submitter claude] [--json]`
- `adin-harness run "<feature>" --plan plan.md --check CMD ...` builds a feature from a superpowers plan (see "Features from a plan")
- `adin-harness resume ID [--answer TEXT] [--json]` (commit hand fixes in the job worktree first; resume refuses uncommitted changes, and ends the job green if the final check now passes)

Untracked files the final check itself creates (`.coverage`, `junit.xml`, build output) are tolerated: they never make the job red or block `resume` (which deletes them; the check rewrites them), and they are never committed.
- `adin-harness status [ID]` (no ID: the last 10 jobs; with ID: the report)
- `adin-harness show ID` (report plus each chunk's adin run ids; replay with `adin visualize --run <id>`)
- `adin-harness clean ID` (removes the worktree; refuses while the job is running)
- `adin-harness stats [--since 7d]` (jobs, local coverage, saved by replan/split, gave up, Claude fixes, infra retries, median job minutes)

Durations: `90s`, `30m`, `2h`, `1h30m`, or a plain number of seconds.

## Exit codes

0 green, 1 red, 2 server down, 3 needs an answer (`resume --answer`), 4 env broken or bad arguments / unknown job / not a repo, 5 GPU busy, 130 interrupted. Unexpected errors print `adin-harness: ERROR <Type>: <msg>` and exit 1 (`ADIN_HARNESS_DEBUG=1` for a traceback).

## Data

Everything lives under `$ADIN_HARNESS_HOME` (default `~/.local/share/adinverse-harness`): `jobs/<id>/` (task.json, state.json, final.json, diff, chunks/) and `dataset.jsonl` (job, chunk and claude_fix rows, each with a `ts`).

## `.adin/harness.json`

Optional, in the repo root:

```json
{"setup": "npm ci", "copy": [".env"]}
```

or, to reuse the source repo's installed dependencies instead of installing per job:

```json
{"link": ["vendor/cache"], "copy": [".env"]}
```

`setup` runs in the new worktree before the baseline check; `link` / `copy` name untracked paths to symlink or copy into it.

Without a `setup`, ignored dependency dirs found in the source repo (`node_modules` at any depth, `.venv`, `venv`) are linked automatically. With a `setup`, they are not, since the setup rebuilds them and would write through the link into your checkout (`npm ci` deletes `node_modules` first). Set `"link_deps": true` to link them anyway. Explicit `link` entries always apply, so never `link` a path your `setup` rebuilds.

Two more optional keys reach every `adin run` the job makes: `"protect": [paths]` (read-only for the model; review findings on them are not routed) and `"steps": N` (the step cap). A plan task whose `Test:` files already exist and fail skips test-first.

## Features from a plan (`--plan`)

```
adin-harness run "orders list page" --plan docs/plans/orders.md --check "<final scoped check>"
```

Chunks come from the plan, not from `adin plan --decompose`. Tasks are the `### Task N: ...` headings (fallback: `## ` headings that hold files or steps) with their `**Files:**` lists (`Create:`, `Modify:`, `Test:`) and steps. When `harness.json` names layers, each task gets a layer from its Create/Modify files (a task touching several layers takes the earliest) and chunks run in layer order, plan order inside a layer; tasks of no known layer run last. Without layers, chunks run in plan order.

Per chunk:

1. Test-first (only when the task lists a `Test:` file and `test_cmd` is set): `adin run --kind add-test --allow <test files> --hint <existing test files>`, goal `write the failing test for: <task>`, check = the scoped test command. The harness inverts the check: the step is green when `adin` exits 0 and the test then fails. The failing test is committed (`harness N test: ...`). Without a test file the step is skipped and the report says so. Two tries without a failing test give the chunk up.
2. Spec (only with `--spec`, once per plan task, after test-first): `adin plan` with 12 steps writes `spec.md` before any code. It settles open points from the rules (rule cards, AGENTS.md), then the repo's conventions, then the newest matching code, and asks only when none of them answers. The spec goes into the brief of the task and its parts; the choices it made alone (`decisions`: decision, basis rule|convention|pattern, source) and its open `questions` reach `final.json` and the text report.
3. `adin run --kind feature-chunk --allow <Create/Modify files, plus their folders' index file when `index_file` is set> --hint <test files>`, check = the scoped test command on the task's tests, then the scoped lint command on its source files; with neither command the job's final check is the chunk's check. The plan task's text goes in as the brief.
4. Commit `harness N: <task>`. A chunk that fails twice is split (by `adin plan --decompose`, or by its files when it thrashed or the decompose gave no parts: files that import one another stay together, each part but the last edits only its own files and is checked by their lint, the last keeps the chunk's check and tests; the files the tests import go in the last part). A chunk of many files is split before it runs. A part may end green with no change (`--may-skip`) when its files need none; a part's open questions go to the last part. A chunk that still fails stops the job, as for any red chunk (hand-fix and `resume`).

After the last chunk and a green final check, every reviewer that is on for the tier (`adin review --conventions|--code|--flow --diff <file> --json`; exit 4 = the role is off) reads the whole diff. Each `important` conventions or code finding goes back to an executor: a finding on a test file, or about missing or weak tests, to `run --kind add-test`, any other to `run --kind fix` (one run per executor per round, brief = the findings plus what happened in earlier rounds). The final check runs after each round: red rolls the round back and stops; green is committed (`harness review N: ...`) and re-reviewed over that round's diff. The loop ends when no important finding is left or after `review_rounds` rounds (default 3, clamped 1..5). Flow findings are only reported. A finding fixed in a round becomes a repo lesson (`adin notes add`). `final.json` `review` has `rounds`, `passed` and `open`; the job stays green either way, and without a reviewer (old `adin`, down server, every role off) only a warning is added.

### Plan-mode keys of `.adin/harness.json`

All optional. With none of them, plan mode orders nothing, runs no scoped tests or lint, and checks each chunk with the job's `--check`.

| Key | Meaning |
|-----|---------|
| `layers` | Layer names in dependency order, for example `["types", "api", "ui"]`. A later layer imports from an earlier one. |
| `layer_rules` | Which layer a source path belongs to: `[{"layer": "types", "contains": "/types/"}, {"layer": "ui", "name_contains": "view"}]`. `contains` is a piece of the lowercased path written with a leading `/`; `name_contains` is a piece of the file name with `-` and `_` removed. The first matching rule wins. |
| `test_cmd` | Scoped test command with `{files}`, for example `"pytest {files}"`. Written as `... --dir DIR ...`, the files are given relative to DIR. |
| `lint_cmd` | Scoped lint command with `{files}`, for example `"ruff check {files}"`. |
| `lint_ext` | Only source files with these extensions are linted, for example `[".py"]` (default: all). |
| `index_file` | A folder's index file, for example `"index.ts"`, that a chunk may edit along with its siblings (default: none). |
| `review_rounds` | Review loop rounds, 1..5 (default 3). |

For a pnpm monorepo, list the `node_modules` dirs under `link` and give no `setup`: they are symlinked into the job worktree (a workspace package that links back into the repo points at the worktree's own copy; nested dirs are also found automatically) and nothing is installed per job.
