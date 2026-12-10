"""The job report, in adin's style: a short text block or one JSON object."""
import json

from .chunks import DONE

MAX_LINES = 40
HEADERS = {"green": "GREEN", "red": "RED", "ask": "NEEDS ANSWER", "server_down": "SERVER DOWN",
           "busy": "GPU BUSY", "env_broken": "ENV BROKEN", "interrupted": "INTERRUPTED"}
ICONS = {"green": "✓", "fixed_by_hand": "✓", "gave_up": "✗", "asked": "?"}
FINAL_GOAL = "make the final check pass: "


def tries(chunk) -> int:
    """adin attempts that reached the model; infra waits (server down, busy) do not count."""
    return len(chunk.runs())


def remaining(res) -> list[dict]:
    """What is left to do: unfinished chunks, or the final check when every chunk is done."""
    left = [{"n": c.n, "goal": c.goal} for c in res.chunks if c.status not in DONE]
    if not left and res.chunks and res.outcome == "red":
        left = [{"n": "final", "goal": FINAL_GOAL + res.check}]
    return left


def test_first(chunk) -> str:
    """How the chunk's test-first step ended (failing | skipped | red), "" for a chunk without one."""
    marks = [a.get("outcome", "") for a in chunk.attempts if a.get("kind") == "test_first"]
    return marks[-1] if marks else ""


def to_dict(res) -> dict:
    d = {
        "job_id": res.job_id, "outcome": res.outcome, "exit_code": res.exit_code,
        "branch": res.branch, "worktree": res.worktree, "diff_path": res.diff_path,
        "chunks": [{"n": c.n, "goal": c.goal, "outcome": c.status, "attempts": tries(c)}
                   for c in res.chunks],
        "remaining": remaining(res),
        "question": res.question, "note": res.note, "seconds": round(res.seconds, 1),
        "decisions": list(getattr(res, "decisions", []) or []),
        "questions": list(getattr(res, "questions", []) or []),
    }
    if res.review is not None:
        d["review"] = res.review
    for c, row in zip(res.chunks, d["chunks"]):
        tf = test_first(c)
        if tf:
            row["test_first"] = tf
    return d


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


REVIEW_SHOWN = 5


def _finding_text(f: dict) -> str:
    flow = " flow" if f.get("role") == "flow" else ""
    return (f"  {f.get('file')}:{f.get('line')} [{f.get('severity')}{flow}] "
            f"{_one_line(f.get('message') or f.get('claim') or '', 90)}")


def _review_lines(review) -> list[str]:
    if review is None:
        return []
    if not review.get("available"):
        return [f"warning: review unavailable ({_one_line(review.get('note') or '?', 120)})"]
    rounds, found = review.get("rounds") or [], review.get("findings") or []
    n_open = len(review.get("open") or [])
    after = f" after {len(rounds)} round{'' if len(rounds) == 1 else 's'}" if rounds else ""
    head = "review: passed" if review.get("passed") else \
        f"review: {n_open} important finding{'' if n_open == 1 else 's'} still open"
    flow = sum(f.get("role") == "flow" for f in found)
    lines = [head + after + (f" (+{flow} advisory flow)" if flow else "") + " (none fail the job)"]
    for r in rounds:
        routed = ", ".join(f"{k} {v}" for k, v in (r.get("routed") or {}).items() if v)
        lines.append(f"  round {r.get('n')}: {len(r.get('findings') or [])} routed ({routed or 'none'}) "
                     f"-> {r.get('outcome')}")
    shown = [f for f in found if f.get("role") == "flow" or f in (review.get("open") or [])] or found
    for f in shown[:REVIEW_SHOWN]:
        lines.append(_finding_text(f))
    if len(shown) > REVIEW_SHOWN:
        lines.append(f"  … {len(shown) - REVIEW_SHOWN} more (see final.json)")
    return lines


def render_text(res) -> str:
    header = (f"⏺ adin-harness {res.job_id} — {HEADERS.get(res.outcome, res.outcome.upper())}"
              f" ({res.seconds:.0f}s)")
    chunk_lines = []
    for c in res.chunks:
        k = tries(c)
        skipped = " [no test file: test-first skipped]" if test_first(c) == "skipped" else ""
        chunk_lines.append(f"  {ICONS.get(c.status, '…')} {c.n} {_one_line(c.goal, 80)}"
                           f" ({k} {'try' if k == 1 else 'tries'}){skipped}")
    tail = []
    if res.question:
        tail.append(f"question: {_one_line(res.question, 300)}")
    if res.note:
        tail.append(f"note: {_one_line(res.note, 300)}")
    decided = [f"decided: {_one_line(d.get('decision', ''), 160)} ({d.get('basis') or 'pattern'}: "
               f"{_one_line(d.get('from', ''), 80)})" for d in getattr(res, "decisions", []) or []]
    tail += _fit(decided, 6, "decisions")
    tail += [f"? unanswered: {_one_line(q, 200)}" for q in (getattr(res, "questions", []) or [])[:3]]
    tail += _review_lines(res.review)
    tail += [f"branch: {res.branch}", f"worktree: {res.worktree}", f"diff: {res.diff_path}"]
    rest = []
    if res.outcome == "red":
        rest = [f"remaining: {r['n']} {_one_line(r['goal'], 80)}" for r in remaining(res)]
    budget = MAX_LINES - 1 - len(tail)
    rest = _fit(rest, max(budget - len(chunk_lines), budget // 2), "remaining")
    chunk_lines = _fit(chunk_lines, budget - len(rest), "chunks")
    return "\n".join([header, *chunk_lines, *tail, *rest])
