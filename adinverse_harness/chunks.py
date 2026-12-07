"""Chunk model and validation of the local model's decomposition.

`adin plan --decompose` returns raw dicts (1-based `depends_on`); `validate`
turns them into clean `Chunk`s, dropping junk and bad references.
"""
from dataclasses import asdict, dataclass, field


RUN_KINDS = ("execute", "replan")  # attempts entries that are `adin run` calls
DONE = ("green", "fixed_by_hand")


class BadDecomposition(Exception):
    pass


@dataclass
class Chunk:
    n: str
    goal: str
    check: str
    files: list[str] = field(default_factory=list)
    needs_thinking: bool = False
    keep_green: bool = False
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"
    attempts: list[dict] = field(default_factory=list)
    check_replaced: bool = False
    # plan-driven chunks (`run --plan`): adin --kind, its file allow-list, the task's
    # test files, the check for the test-first step, the layer and the plan task's text
    kind: str = ""
    allow: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    test_check: str = ""
    layer: str = ""
    body: str = ""
    may_skip: bool = False  # a file-split part: its files may need no change, so done needs no diff

    def to_dict(self) -> dict:
        return asdict(self)

    def runs(self) -> list[dict]:
        """The attempts that were `adin run` calls (not infra waits or rung markers)."""
        return [a for a in self.attempts if a.get("kind") in RUN_KINDS]

    @classmethod
    def from_dict(cls, d: dict) -> "Chunk":
        return cls(**d)


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _ref(value) -> int | None:
    # bool is an int subclass; True must not count as chunk 1.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def validate(raw: list, final_check: str, prefix: str = "", max_chunks: int = 12) -> list[Chunk]:
    kept = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        goal = _text(item.get("goal"))
        if goal is None:
            continue
        kept.append((goal, item))
    kept = kept[:max_chunks]
    if not kept:
        raise BadDecomposition("no usable chunks")

    out: list[Chunk] = []
    for pos, (goal, item) in enumerate(kept, start=1):
        raw_deps = item.get("depends_on")
        if not isinstance(raw_deps, list):
            raw_deps = []
        deps: list[str] = []
        for ref in raw_deps:
            r = _ref(ref)
            if r is None or not (1 <= r < pos):
                continue
            n = prefix + str(r)
            if n not in deps:
                deps.append(n)
        files = item.get("files")
        files = [f for f in files if isinstance(f, str)] if isinstance(files, list) else []
        out.append(Chunk(
            n=prefix + str(pos),
            goal=goal,
            check=_text(item.get("check")) or final_check,
            files=files,
            needs_thinking=item.get("needs_thinking") is True,
            keep_green=item.get("keep_green") is True,
            depends_on=deps,
        ))
    return out


def whole_task(task: str, final_check: str) -> list[Chunk]:
    return [Chunk(n="1", goal=task, check=final_check, needs_thinking=True, keep_green=False)]
