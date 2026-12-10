"""Plan-driven chunks: parse a superpowers plan, map each task to a layer, order by layer.

Everything project-specific comes from `<repo>/.adin/harness.json` (see `load_config`); with no config there are
no layers (tasks keep plan order), no test command and no lint command, so a chunk's check is the job's check."""
import json
import re
import posixpath
import shlex
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .chunks import Chunk

OTHER = "other"  # no recognised layer: runs after the known ones, in plan order

# Extensions an import specifier may carry; the stem of a file name is matched against the specifier's last segment.
IMPORT_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py")

_TASK = re.compile(r"^###\s+Task\s+([^:\s]+)\s*:?\s*(.*?)\s*$")
_H2 = re.compile(r"^##\s+(.*?)\s*$")
_FILE_LINE = re.compile(r"^\s*[-*]\s*\**(Create|Modify|Test)\**\s*:?\**\s*(.+?)\s*$", re.IGNORECASE)
_STEP = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*(.+?)\s*$")
_TICKS = re.compile(r"`([^`]+)`")
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")


class BadPlan(Exception):
    pass


@dataclass
class Task:
    n: str
    title: str
    create: list[str] = field(default_factory=list)
    modify: list[str] = field(default_factory=list)
    test: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    body: str = ""

    def to_dict(self) -> dict:
        return {"n": self.n, "title": self.title, "create": self.create, "modify": self.modify,
                "test": self.test, "steps": self.steps}


def _paths(text: str) -> list[str]:
    found = _TICKS.findall(text) or [p.strip() for p in text.split(",")]
    out = []
    for raw in found:
        p = _LINE_SUFFIX.sub("", raw.strip().strip("*").strip())
        if p and " " not in p and p not in out:
            out.append(p)
    return out


def _sections(text: str) -> list[tuple[str, str, list[str]]]:
    """(n, title, body lines) per task heading; `### Task N:` first, else `## ` headings."""
    lines = text.splitlines()
    for fallback in (False, True):
        out: list[tuple[str, str, list[str]]] = []
        in_fence = False
        for line in lines:
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
            m = None if in_fence else (_H2.match(line) if fallback else _TASK.match(line))
            if m:
                if fallback:
                    out.append((str(len(out) + 1), m.group(1), []))
                else:
                    out.append((m.group(1), m.group(2) or f"Task {m.group(1)}", []))
            elif out:
                out[-1][2].append(line)
        if out:
            return out
    return []


def parse(text: str) -> list[Task]:
    tasks = []
    sections = _sections(text)
    is_fallback = bool(sections) and not any(_TASK.match(l) for l in text.splitlines())
    for n, title, body in sections:
        t = Task(n=n, title=title, body="\n".join(body).strip())
        for line in body:
            fm = _FILE_LINE.match(line)
            if fm:
                bucket = {"create": t.create, "modify": t.modify, "test": t.test}[fm.group(1).lower()]
                bucket += [p for p in _paths(fm.group(2)) if p not in bucket]
                continue
            sm = _STEP.match(line)
            if sm:
                t.steps.append(sm.group(1))
        if is_fallback and not (t.create or t.modify or t.test or t.steps):
            continue  # prose section (overview, notes), not a task
        tasks.append(t)
    return tasks


def _norm(p: str) -> str:
    return "/" + PurePosixPath(p).as_posix().lower().lstrip("/")


def layer_of(path: str, cfg: dict | None = None) -> str | None:
    """The layer a source file belongs to under harness.json `layer_rules`, or None. The first rule that matches
    wins; a rule is {"layer": name, "contains": text, "name_contains": text}: `contains` is a piece of the
    lowercased path (written with a leading "/", so "/types/" matches a folder), `name_contains` a piece of the file
    name with "-" and "_" removed. A rule with neither never matches."""
    p = _norm(path)
    name = p.rsplit("/", 1)[-1].replace("-", "").replace("_", "")
    for r in (cfg or {}).get("layer_rules") or []:
        if not isinstance(r, dict) or not r.get("layer"):
            continue
        if (r.get("contains") and str(r["contains"]).lower() in p) or \
                (r.get("name_contains") and str(r["name_contains"]).lower() in name):
            return str(r["layer"])
    return None


def is_test_file(path: str) -> bool:
    p = _norm(path)
    return bool(re.search(r"\.(test|spec)\.[a-z]+$", p) or "/__tests__/" in p or "/tests/" in p)


def layers(cfg: dict | None = None) -> list[str]:
    """harness.json `layers`: layer names in dependency order (a later layer imports from an earlier one)."""
    raw = (cfg or {}).get("layers")
    return [str(x) for x in raw] if isinstance(raw, list) else []


def task_layer(task: Task, cfg: dict | None = None) -> str:
    """The earliest layer among the task's Create/Modify files (OTHER when none is recognised)."""
    names = layers(cfg)
    ranks = [names.index(l) for f in task.create + task.modify
             if (l := layer_of(f, cfg)) is not None and l in names]
    return names[min(ranks)] if ranks else OTHER


def order(tasks: list[Task], cfg: dict | None = None) -> list[Task]:
    """Tasks by layer; tasks of one layer, and tasks of no known layer (last), keep plan order. No layers: unchanged."""
    names = layers(cfg)
    rank = {l: i for i, l in enumerate(names)}
    return sorted(tasks, key=lambda t: rank.get(task_layer(t, cfg), len(names)))  # stable


def _dirs_index(files: list[str], index_file: str = "") -> list[str]:
    """The folder index (harness.json `index_file`, e.g. "index.ts") of each file's folder: re-exports the chunk may
    need to touch. No `index_file`: none."""
    out = []
    if not index_file:
        return out
    stem = index_file.rsplit(".", 1)[0] + "."
    for f in files:
        d = PurePosixPath(f).parent
        if PurePosixPath(f).name.startswith(stem) or str(d) == ".":
            continue
        idx = (d / index_file).as_posix()
        if idx not in files and idx not in out:
            out.append(idx)
    return out


def load_config(source: Path) -> dict:
    """`<source>/.adin/harness.json` ({} when missing or unreadable). Plan-mode keys, all optional:
      layers        [name, ...]  dependency order of layers (default: none, plan order)
      layer_rules   [{"layer", "contains", "name_contains"}, ...]  which layer a source path belongs to
      test_cmd      template with {files}: runs a task's test files (default: none)
      lint_cmd      template with {files}: lints a task's source files (default: none)
      lint_ext      [".ts", ...] only these source files are linted (default: all)
      index_file    "index.ts": a folder's index file may be edited along with its siblings (default: none)
    A template written `... --dir DIR ...` gets the files relative to DIR. Other keys (`protect`, `steps`, `copy`,
    `review_rounds`, ...) are read elsewhere."""
    p = source / ".adin" / "harness.json"
    try:
        cfg = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _lint_ext(cfg: dict) -> tuple:
    raw = cfg.get("lint_ext")
    return tuple(str(x) for x in raw) if isinstance(raw, list) else ()


def _cmd(template: str, files: list[str]) -> str:
    """Fill {files} (repo-relative); after `--dir DIR` in the template the files are written relative to DIR."""
    toks = template.split()
    d = next((toks[k + 1] for k, t in enumerate(toks[:-1]) if t == "--dir"), "")
    rel = [posixpath.relpath(f, d) if d else f for f in files]
    return template.replace("{files}", " ".join(shlex.quote(f) for f in rel))


def at_once(test: str, lint: str) -> str:
    """One POSIX-sh check that runs the tests and the lint at the same time (each ~10-20 s on a cold cache)
    and fails when either fails. The lint output prints first, so the test failures stay at the end, where
    the agent's digest looks."""
    return (f'T=$(mktemp -d); ( {test} ) >"$T/test" 2>&1 & P=$!; ( {lint} ) >"$T/lint" 2>&1; L=$?; '
            f'wait $P; R=$?; cat "$T/lint" "$T/test"; rm -rf "$T"; [ $R -eq 0 ] && [ $L -eq 0 ]')


def build_chunks(tasks: list[Task], final_check: str, cfg: dict | None = None) -> list[Chunk]:
    """Ordered Chunks for the tasks; check = the task's tests (must pass) then the lint of its source, each when
    harness.json gives its command; with neither, the chunk is checked by `final_check`."""
    cfg = cfg or {}
    test_tpl = cfg.get("test_cmd") or ""
    lint_tpl = cfg.get("lint_cmd") or ""
    lint_ext = _lint_ext(cfg)
    index_file = str(cfg.get("index_file") or "")
    out = []
    for pos, t in enumerate(order(tasks, cfg), start=1):
        source = t.create + [m for m in t.modify if m not in t.create]
        source = [f for f in source if not is_test_file(f) or f not in t.test]
        tests = list(t.test)
        allow = source + _dirs_index(source, index_file)
        lint = [f for f in source if not lint_ext or f.endswith(lint_ext)]
        parts = ([_cmd(test_tpl, tests)] if tests and test_tpl else []) + \
                ([_cmd(lint_tpl, lint)] if lint and lint_tpl else [])
        out.append(Chunk(
            n=str(pos), goal=t.title, check=at_once(*parts) if len(parts) == 2 else (parts or [final_check])[0],
            files=source, keep_green=True, kind="feature-chunk", allow=allow, tests=tests,
            test_check=_cmd(test_tpl, tests) if tests and test_tpl else "", layer=task_layer(t, cfg),
            body=t.body))
    return out


IMPORT_SPEC = re.compile(r"""(?:from|import|require\()\s*['"]([^'"]+)['"]""")


def _stem(path: str) -> str:
    """a/b/index.ts -> b, a/b/c.test.ts -> c.test, a/b/c.ts -> c."""
    base = posixpath.basename(path).rsplit(".", 1)[0]
    return posixpath.basename(posixpath.dirname(path)) if base == "index" else base


def _import_links(files: list[str], root: Path | None) -> list[tuple[str, str]]:
    """Pairs (a, b) where file a imports file b, by the last segment of a's import specifiers matched to the
    other files' names (only names that one file of the list has). Files not on disk yet have no imports."""
    if root is None:
        return []
    by_stem: dict[str, list[str]] = {}
    for f in files:
        by_stem.setdefault(_stem(f), []).append(f)
    links = []
    for a in files:
        try:
            text = (root / a).read_text(errors="replace")
        except OSError:
            continue
        for spec in IMPORT_SPEC.findall(text):
            seg = spec.rstrip("/").rsplit("/", 1)[-1]
            seg = seg.rsplit(".", 1)[0] if seg.endswith(IMPORT_EXTS) else seg
            hit = by_stem.get(seg, [])
            if len(hit) == 1 and hit[0] != a:
                links.append((a, hit[0]))
    return links


def split_by_files(chunk: Chunk, cfg: dict | None = None, max_parts: int = 4, root: Path | None = None) -> list[Chunk]:
    """Parts of a plan chunk whose files do not fit one context, in the plan's file order: files that import one
    another go in one part (for example a dialog with the field component it renders), the rest by folder.

    Each part but the last edits only its own files and is checked by their lint; the last may edit any file
    of the chunk and keeps the chunk's check, so the task's tests decide. Fewer than 4 source files: no parts.
    """
    source = [f for f in chunk.files if not is_test_file(f)]
    if len(source) < 4:
        return []
    parent = {f: f for f in source}

    def find(f: str) -> str:
        while parent[f] != f:
            parent[f] = parent[parent[f]]
            f = parent[f]
        return f

    linked = set()
    for a, b in _import_links(source, root):
        parent[find(b)] = find(a)
        linked |= {a, b}
    first_in_dir: dict[str, str] = {}
    for f in source:  # a file with no import link joins its folder's other unlinked files
        if f in linked:
            continue
        d = posixpath.dirname(f)
        if d in first_in_dir:
            parent[find(f)] = find(first_in_dir[d])
        else:
            first_in_dir[d] = f
    groups: list[list[str]] = []
    by_root: dict[str, list[str]] = {}
    for f in source:
        r = find(f)
        if r not in by_root:
            by_root[r] = []
            groups.append(by_root[r])
        by_root[r].append(f)
    while max(len(g) for g in groups) > 4:  # a big group is halved
        k = max(range(len(groups)), key=lambda i: len(groups[i]))
        g = groups[k]
        groups[k:k + 1] = [g[:(len(g) + 1) // 2], g[(len(g) + 1) // 2:]]
    while len(groups) > max_parts:  # the smallest group joins its smaller neighbour
        k = min(range(len(groups)), key=lambda i: len(groups[i]))
        j = k - 1 if k == len(groups) - 1 or (k > 0 and len(groups[k - 1]) <= len(groups[k + 1])) else k + 1
        lo, hi = sorted((j, k))
        groups[lo:hi + 1] = [groups[lo] + groups[hi]]
    if len(groups) < 2:
        return []
    tests = list(dict.fromkeys([f for f in chunk.files if is_test_file(f)] + list(chunk.tests)))
    tested = {b for a, b in _import_links(tests + source, root) if a in tests and b in parent}
    # the files the tests import go last: only the last part keeps the tests as its check (a part checked by lint
    # alone may leave its files unchanged, and the last part would be left with every failure)
    groups.sort(key=lambda g: sum(f in tested for f in g))
    lint_tpl = (cfg or {}).get("lint_cmd") or ""
    lint_ext = _lint_ext(cfg or {})
    index_file = str((cfg or {}).get("index_file") or "")
    parts, done = [], []
    for i, g in enumerate(groups, start=1):
        last = i == len(groups)
        rest = [f for h in groups[i:] for f in h]
        if last:
            note = (f"Part {i} of {len(groups)}: change {', '.join(g)}. Earlier parts already changed "
                    f"{', '.join(done)}; finish the task so its tests pass (you may fix any of its files).")
            check, allow = chunk.check, list(chunk.allow)
        else:
            note = (f"Part {i} of {len(groups)}: make this task's changes in {', '.join(g)}, and in no other file. "
                    f"Later parts take {', '.join(rest)}; the task's tests may still fail after this part. Its check "
                    "is the lint of these files. The task's title and plan decide what each file needs: a file the "
                    "task leaves as it is stays unchanged; when none of them needs a change, run check and call done.")
            lint = [f for f in g if not lint_ext or f.endswith(lint_ext)]
            check = _cmd(lint_tpl, lint) if lint and lint_tpl else "true"
            allow = g + _dirs_index(g, index_file)
        parts.append(Chunk(n=f"{chunk.n}.{i}", goal=f"{chunk.goal}\n\n{note}", check=check, files=list(g),
                           keep_green=True, kind=chunk.kind, allow=allow, tests=list(chunk.tests),
                           test_check=chunk.test_check, layer=chunk.layer, body=chunk.body, may_skip=not last))
        done += g
    return parts
