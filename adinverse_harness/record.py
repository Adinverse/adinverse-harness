"""Per-job files under jobs/<id>/ and the shared dataset.jsonl (the spec's "Recording")."""
import json
import os
import time
from dataclasses import asdict
from pathlib import Path

from . import paths, report


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str) + "\n")
    os.replace(tmp, path)


def cfg_dict(cfg) -> dict:
    d = asdict(cfg)
    d["cwd"] = str(cfg.cwd)
    return d


def workspace_dict(ws) -> dict:
    return {"source": str(ws.source), "path": str(ws.path), "branch": ws.branch,
            "base": ws.base, "subdir": ws.subdir, "excluded": list(ws.excluded)}


def save_task(job_id: str, cfg, ws) -> None:
    _write_json(paths.job_dir(job_id) / "task.json", {
        "job_id": job_id, "task": cfg.task, "check": cfg.check, "brief": cfg.brief,
        "submitter": cfg.submitter, "repo": str(ws.source), "subdir": ws.subdir,
        "base": ws.base, "branch": ws.branch, "worktree": str(ws.path),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })


def save_decompose(job_id: str, raw, chunks) -> None:
    _write_json(paths.job_dir(job_id) / "decompose.json",
                {"raw": raw, "chunks": [c.to_dict() for c in chunks]})


def chunk_dir(job_id: str, n: str) -> Path:
    return paths.job_dir(job_id) / "chunks" / n


def save_plan(job_id: str, n: str, text: str, name: str = "plan.md") -> Path:
    p = chunk_dir(job_id, n) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text.rstrip() + "\n")
    return p


def save_split(job_id: str, n: str, raw, children) -> None:
    _write_json(chunk_dir(job_id, n) / "split.json",
                {"raw": raw, "chunks": [c.to_dict() for c in children]})


def save_attempt(job_id: str, chunk, attempt_no: int, adin_result) -> Path:
    p = chunk_dir(job_id, chunk.n) / "attempts" / f"{attempt_no}.json"
    _write_json(p, {"n": chunk.n, "attempt": attempt_no, "goal": chunk.goal, "check": chunk.check,
                    "run_id": adin_result.data.get("run_id"), "exit_code": adin_result.exit_code,
                    "report": adin_result.data, "stderr_tail": adin_result.stderr_tail})
    return p


def save_test_first(job_id: str, chunk, attempt_no: int, agent_result) -> Path:
    p = chunk_dir(job_id, chunk.n) / "test-first" / f"{attempt_no}.json"
    _write_json(p, {"n": chunk.n, "attempt": attempt_no, "check": chunk.test_check,
                    "run_id": agent_result.data.get("run_id"), "exit_code": agent_result.exit_code,
                    "report": agent_result.data, "stderr_tail": agent_result.stderr_tail})
    return p


def save_state(job_id: str, state: dict) -> None:
    _write_json(paths.job_dir(job_id) / "state.json", state)


def load_state(job_id: str) -> dict:
    return json.loads((paths.job_dir(job_id) / "state.json").read_text())


def save_final(job_id: str, result) -> None:
    _write_json(paths.job_dir(job_id) / "final.json", report.to_dict(result))


def append_dataset(row: dict) -> None:
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **row}
    with open(paths.home() / "dataset.jsonl", "a") as f:
        f.write(json.dumps(row, default=str) + "\n")
