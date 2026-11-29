"""`adin-harness stats`: what the local model handled, from dataset.jsonl."""
import json
import statistics
from datetime import datetime, timedelta

from . import paths


def _rows(since: timedelta | None) -> list[dict]:
    p = paths.home() / "dataset.jsonl"
    if not p.exists():
        return []
    cutoff = datetime.now().astimezone() - since if since else None
    out = []
    for line in p.read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if cutoff and row.get("ts"):  # rows without a ts are always included
            try:
                if datetime.fromisoformat(row["ts"]) < cutoff:
                    continue
            except ValueError:
                pass
        out.append(row)
    return out


def compute(since: timedelta | None) -> dict:
    rows = _rows(since)
    chunk_rows = [r for r in rows if r.get("kind") == "chunk"]
    keys = {(r.get("job_id"), str(r.get("n"))) for r in chunk_rows}
    # a split parent is summarised by its children, so it is not a chunk of its own
    parents = {k for k in keys if any(o[0] == k[0] and o[1].startswith(k[1] + ".") for o in keys)}
    leaves = [r for r in chunk_rows if (r.get("job_id"), str(r.get("n"))) not in parents]
    kinds = lambda r: [a.get("kind") for a in r.get("attempts") or []]  # noqa: E731
    jobs: dict[str, dict] = {}
    for r in rows:
        if r.get("kind") == "job":
            jobs[r.get("job_id")] = r  # a resumed job writes again: the last row wins
    secs = [float(j.get("seconds") or 0) for j in jobs.values()]
    return {
        "jobs": len(jobs),
        "green": sum(r.get("outcome") == "green" for r in leaves),
        "total": len(leaves),
        "replan": sum(r.get("outcome") == "green" and "replan" in kinds(r) for r in leaves),
        "split": sum(r.get("outcome") == "green" for r in chunk_rows
                     if (r.get("job_id"), str(r.get("n"))) in parents),
        "gave_up": sum(r.get("outcome") == "gave_up" for r in leaves),
        "claude_fixes": sum(r.get("kind") == "claude_fix" for r in rows),
        "infra": sum(int(j.get("infra_retries") or 0) for j in jobs.values())
                 + sum(k == "infra" for r in chunk_rows for k in kinds(r)),
        "median_min": round(statistics.median(secs) / 60) if secs else 0,
    }


def render(s: dict) -> str:
    pct = round(100 * s["green"] / s["total"]) if s["total"] else 0
    return "\n".join([
        f"jobs: {s['jobs']}",
        f"local coverage: {s['green']}/{s['total']} chunks green locally ({pct}%)",
        f"saved by replan: {s['replan']}",
        f"saved by split: {s['split']}",
        f"gave up: {s['gave_up']}",
        f"claude fixes: {s['claude_fixes']}",
        f"infra retries: {s['infra']}",
        f"median job minutes: {s['median_min']}",
    ])
