"""The job report, in adin's style: a short text block or one JSON object."""
import json

MAX_LINES = 40
HEADERS = {"green": "GREEN", "red": "RED", "ask": "NEEDS ANSWER", "server_down": "SERVER DOWN",
           "busy": "GPU BUSY", "env_broken": "ENV BROKEN", "interrupted": "INTERRUPTED"}
ICONS = {"green": "✓", "gave_up": "✗", "asked": "?"}


def tries(chunk) -> int:
    """adin attempts that reached the model; infra waits (server down, busy) do not count."""
    return sum(a.get("kind") != "infra" for a in chunk.attempts)


def remaining(res) -> list:
    return [c for c in res.chunks if c.status != "green"]


def to_dict(res) -> dict:
    return {
        "job_id": res.job_id, "outcome": res.outcome, "exit_code": res.exit_code,
        "branch": res.branch, "worktree": res.worktree, "diff_path": res.diff_path,
        "chunks": [{"n": c.n, "goal": c.goal, "outcome": c.status, "attempts": tries(c)}
                   for c in res.chunks],
        "remaining": [{"n": c.n, "goal": c.goal} for c in remaining(res)],
        "question": res.question, "note": res.note, "seconds": round(res.seconds, 1),
    }


def render_json(res) -> str:
    return json.dumps(to_dict(res))


def _one_line(text: str, width: int = 100) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


def _fit(lines: list[str], budget: int, what: str) -> list[str]:
    if len(lines) <= budget:
        return lines
    keep = max(budget - 1, 0)
    return lines[:keep] + [f"  … {len(lines) - keep} more {what} (see final.json)"]


def render_text(res) -> str:
    header = (f"⏺ adin-harness {res.job_id} — {HEADERS.get(res.outcome, res.outcome.upper())}"
              f" ({res.seconds:.0f}s)")
    chunk_lines = []
    for c in res.chunks:
        k = tries(c)
        chunk_lines.append(f"  {ICONS.get(c.status, '…')} {c.n} {_one_line(c.goal, 80)}"
                           f" ({k} {'try' if k == 1 else 'tries'})")
    tail = []
    if res.question:
        tail.append(f"question: {_one_line(res.question, 300)}")
    if res.note:
        tail.append(f"note: {_one_line(res.note, 300)}")
    tail += [f"branch: {res.branch}", f"worktree: {res.worktree}", f"diff: {res.diff_path}"]
    rest = []
    if res.outcome == "red":
        rest = [f"remaining: {c.n} {_one_line(c.goal, 80)}" for c in remaining(res)]
    budget = MAX_LINES - 1 - len(tail)
    rest = _fit(rest, max(budget - len(chunk_lines), budget // 2), "remaining")
    chunk_lines = _fit(chunk_lines, budget - len(rest), "chunks")
    return "\n".join([header, *chunk_lines, *tail, *rest])
