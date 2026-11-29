# adinverse-harness

`adin-harness` splits a big coding task into chunks and runs each one through the `adin` CLI, talking to it only via subprocess and `--json`. Standard library only, Python 3.12.

Install: `ln -s "$PWD/adin-harness" ~/.local/bin/adin-harness`

## Commands

- `adin-harness run "<task>" --check CMD [--brief TEXT|@file] [--repo .] [--wait 30m] [--timeout 2h] [--submitter claude] [--json]`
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
