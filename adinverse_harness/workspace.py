"""The job's isolated git worktree: creation, dirty-tree snapshot, provisioning.

The source tree (the submitter's checkout) is only ever read, apart from
`git worktree add/remove` and `git branch -d`.
"""
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from adinverse_harness import paths

SNAPSHOT_MSG = "harness base: snapshot of uncommitted work"
FALLBACK_NAME = "adin-harness"
FALLBACK_EMAIL = "adin-harness@localhost"
PROVISIONED = "provisioned.json"
LINK_DIRS = ("node_modules", ".venv", "venv")
TOP_LINKS = (".adin", ".codegraph")


class NotARepo(Exception):
    pass


class EnvBroken(Exception):
    pass


def _git(args: list[str], cwd: Path, check: bool = True) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          capture_output=True, text=True).stdout


def _git_ok(args: list[str], cwd: Path) -> bool:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True).returncode == 0


def _identity(cwd: Path) -> list[str]:
    """-c overrides for whichever of user.name/user.email is unset."""
    out = []
    for key, fallback in (("user.name", FALLBACK_NAME), ("user.email", FALLBACK_EMAIL)):
        if not _git(["config", key], cwd, check=False).strip():
            out += ["-c", f"{key}={fallback}"]
    return out


def _pathspec(excluded: list[str]) -> list[str]:
    return ["--", ".", *(f":(exclude,literal){p}" for p in excluded)]


def _commit_all(cwd: Path, message: str, excluded: list[str] | tuple[str, ...] = ()) -> str | None:
    _git(["add", "-A", *_pathspec(list(excluded))], cwd)
    if _git_ok(["diff", "--cached", "--quiet"], cwd):
        return None
    # --no-verify: the source repo's hooks must not gate harness (local-model) commits.
    _git([*_identity(cwd), "commit", "-q", "--no-verify", "-m", message], cwd)
    return _git(["rev-parse", "HEAD"], cwd).strip()


@dataclass
class Workspace:
    source: Path
    path: Path
    branch: str
    base: str
    subdir: str
    # provisioned paths not ignored in the worktree; kept out of commit() and diff()
    excluded: list[str] = field(default_factory=list)

    @property
    def cwd(self) -> Path:
        return self.path / self.subdir if self.subdir else self.path

    def commit(self, message: str, also_excluded: list[str] | tuple[str, ...] = ()) -> str | None:
        return _commit_all(self.path, message, [*self.excluded, *also_excluded])

    def diff(self, also_excluded: list[str] | tuple[str, ...] = ()) -> str:
        """base vs the worktree, untracked files included; the index is left as it was."""
        spec = _pathspec([*self.excluded, *also_excluded])
        new = [rel for xy, rel in _status_entries(self.path, spec) if xy == "??"]
        # intent-to-add makes `git diff` show untracked files; undone below so a later
        # `rm` of such a file leaves a clean tree rather than a ` D` entry
        _git_paths(["add", "-N"], new, self.path)
        try:
            return _git(["diff", "--no-ext-diff", "--no-color", self.base, *spec], self.path)
        finally:
            _git_paths(["reset", "-q"], new, self.path)

    def diff_range(self, rev: str) -> str:
        """Committed changes rev..HEAD (provisioned paths left out)."""
        return _git(["diff", "--no-ext-diff", "--no-color", rev, "HEAD",
                     *_pathspec(self.excluded)], self.path)

    def reset_to(self, rev: str) -> None:
        """Drop every commit after rev (tracked files only: untracked check output stays)."""
        _git(["reset", "-q", "--hard", rev], self.path)

    def commits_since(self, rev: str) -> list[str]:
        return _git(["rev-list", "--reverse", f"{rev}..HEAD"], self.path).split()

    def head(self) -> str:
        return _git(["rev-parse", "HEAD"], self.path).strip()

    def dirty(self) -> list[str]:
        """Uncommitted changes in the worktree (provisioned paths left out)."""
        return _dirty_entries(self.path, _pathspec(self.excluded))

    def untracked(self) -> list[str]:
        """Untracked, non-ignored files in the worktree (provisioned paths left out)."""
        return [rel for xy, rel in _status_entries(self.path, _pathspec(self.excluded))
                if xy == "??"]


def _git_paths(args: list[str], rels: list[str], cwd: Path) -> None:
    """`git <args>` on exactly these literal paths (none: nothing runs)."""
    if not rels:
        return
    subprocess.run(["git", "--literal-pathspecs", *args, "--pathspec-from-file=-",
                    "--pathspec-file-nul"], cwd=cwd, check=True, capture_output=True,
                   input="\0".join(rels) + "\0", text=True)


def _status_entries(source: Path, spec: list[str] | None = None) -> list[tuple[str, str]]:
    """(XY, path relative to toplevel) for every path that differs from HEAD, incl. untracked."""
    # --no-optional-locks: status must not refresh (write) the submitter's .git/index
    raw = _git(["--no-optional-locks", "status", "--porcelain=v1", "-z", "--untracked-files=all",
                *(spec or [])], source)
    fields = raw.split("\0")
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, rel = entry[:2], entry[3:]
        out.append((xy, rel))
        if "R" in xy or "C" in xy:  # next field is the original path
            out.append((xy, fields[i]))
            i += 1
    return out


def _dirty_entries(source: Path, spec: list[str] | None = None) -> list[str]:
    """Paths (relative to toplevel) that differ from HEAD, incl. untracked non-ignored."""
    return [rel for _, rel in _status_entries(source, spec)]


def remove_untracked(ws: Workspace, rels: list[str]) -> list[str]:
    """Delete these untracked files from the worktree; returns the ones removed."""
    gone = []
    for rel in rels:
        dst = ws.path / rel
        if _dst_ok(dst, ws.path) and (dst.is_file() or dst.is_symlink()):
            dst.unlink()
            gone.append(rel)
    return gone


def _within(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def _dst_ok(dst: Path, root: Path) -> bool:
    """dst's directory, with symlinked ancestors resolved, lies inside root.

    Guards against writing (or unlinking) through a just-made link into the source.
    """
    return _within(dst.parent.resolve(), root.resolve())


def _copy_path(src: Path, dst: Path) -> None:
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    else:
        shutil.copy2(src, dst)


def _apply_snapshot(source: Path, worktree: Path, rels: list[str]) -> None:
    for rel in dict.fromkeys(rels):
        src, dst = source / rel, worktree / rel
        if not _dst_ok(dst, worktree):
            continue
        if src.is_symlink() or src.is_file():
            _copy_path(src, dst)
        elif not src.exists():
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
        # directories (e.g. submodules) are left alone


def create(cwd: Path, job_id: str) -> Workspace:
    cwd = Path(cwd)
    if not cwd.is_dir():
        raise NotARepo(f"{cwd} is not a directory")
    try:
        top = Path(_git(["rev-parse", "--show-toplevel"], cwd).strip()).resolve()
        subdir = _git(["rev-parse", "--show-prefix"], cwd).strip().rstrip("/")
        head = _git(["rev-parse", "HEAD"], top).strip()
    except subprocess.CalledProcessError as e:
        raise NotARepo(f"{cwd} is not inside a git repository with a commit: "
                       f"{(e.stderr or '').strip()}") from None

    wt = paths.job_dir(job_id) / "worktree"
    wt.parent.mkdir(parents=True, exist_ok=True)
    branch = f"harness/{job_id}"
    _git(["worktree", "add", "-q", "-b", branch, str(wt), head], top)

    base = head
    dirty = _dirty_entries(top)
    if dirty:
        _apply_snapshot(top, wt, dirty)
        base = _commit_all(wt, SNAPSHOT_MSG) or head
    return Workspace(source=top, path=wt, branch=branch, base=base, subdir=subdir)


def _ignored(source: Path, rel: str) -> bool:
    return _git_ok(["check-ignore", "-q", "--", rel], source)


def read_excluded(job_id: str) -> list[str]:
    """The `excluded` list a previous provision() persisted for this job."""
    p = paths.job_dir(job_id) / PROVISIONED
    return json.loads(p.read_text()).get("excluded", []) if p.is_file() else []


def _scan(source: Path) -> tuple[list[str], list[str]]:
    """(ignored dirs to link, ignored .env* files to copy), relative posix paths."""
    links, envs = [], []
    for dirpath, dirnames, filenames in os.walk(source):
        here = Path(dirpath)
        keep = []
        for d in dirnames:
            if d == ".git":
                continue
            if d in LINK_DIRS:
                rel = (here / d).relative_to(source).as_posix()
                if _ignored(source, rel):
                    links.append(rel)
                if d == "node_modules" or rel in links:
                    continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            if f.startswith(".env") and f != ".env.example":
                rel = (here / f).relative_to(source).as_posix()
                if _ignored(source, rel):
                    envs.append(rel)
    for name in TOP_LINKS:
        if (source / name).is_dir() and _ignored(source, name):
            links.append(name)
    return sorted(links), sorted(envs)


NM_SKIP = (".cache", ".vite")  # per-checkout caches: the job worktree builds its own


def _nm_entry(ws: Workspace, src: Path, dst: Path) -> None:
    """A workspace package (a link into the source repo outside node_modules, e.g. @scope/lib -> packages/lib)
    points at the job worktree's copy, so tests see the job's own edits to that package."""
    target = Path(os.path.realpath(src))
    try:
        rel = target.relative_to(Path(os.path.realpath(ws.source)))
    except ValueError:
        rel = None
    os.symlink(ws.path / rel if src.is_symlink() and rel is not None and "node_modules" not in rel.parts else src, dst)


def _link_node_modules(ws: Workspace, src: Path, dst: Path) -> None:
    dst.mkdir(parents=True)
    for entry in sorted(src.iterdir()):
        if entry.name in NM_SKIP:
            continue
        if entry.name.startswith("@") and entry.is_dir() and not entry.is_symlink():
            (dst / entry.name).mkdir()
            for sub in sorted(entry.iterdir()):
                _nm_entry(ws, sub, dst / entry.name / sub.name)
        else:
            _nm_entry(ws, entry, dst / entry.name)


def _link(ws: Workspace, rel: str) -> bool:
    src, dst = ws.source / rel, ws.path / rel
    if not src.exists() or dst.exists() or dst.is_symlink() or not _dst_ok(dst, ws.path):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.name == "node_modules" and src.is_dir() and not src.is_symlink():
        _link_node_modules(ws, src, dst)
    else:
        os.symlink(src, dst)
    return True


def _copy(ws: Workspace, rel: str) -> bool:
    src, dst = ws.source / rel, ws.path / rel
    if not src.exists() or not _dst_ok(dst, ws.path):
        return False
    if src.is_dir() and not src.is_symlink():
        if dst.is_symlink():  # never copy through a link into its target
            return False
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        _copy_path(src, dst)
    return True


def _config_rel(ws: Workspace, raw: object) -> str:
    """A harness.json path, confined to the source tree and the worktree."""
    pure = PurePosixPath(str(raw)) if isinstance(raw, str) else None
    if pure is None or not raw or pure.is_absolute() or ".." in pure.parts:
        raise EnvBroken(f"harness.json: path {raw!r} must be relative and inside the repo")
    rel = pure.as_posix()
    # the final component may itself be a symlink (e.g. a shared store); its ancestors may not escape
    if not _dst_ok(ws.source / rel, ws.source) or not _dst_ok(ws.path / rel, ws.path):
        raise EnvBroken(f"harness.json: path {raw!r} resolves outside the repo")
    return rel


def provision(ws: Workspace) -> list[str]:
    links, copies = _scan(ws.source)
    setup = None
    cfg_path = ws.source / ".adin" / "harness.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text())
        except json.JSONDecodeError as e:
            raise EnvBroken(f"{cfg_path}: invalid JSON: {e}") from None
        setup = cfg.get("setup")
        if setup and not cfg.get("link_deps"):
            # setup (e.g. `npm ci`) rebuilds the deps; through a link it would wipe the source's copy
            links = [rel for rel in links if PurePosixPath(rel).name not in LINK_DIRS]
        links += [_config_rel(ws, p) for p in cfg.get("link", [])]
        copies += [_config_rel(ws, p) for p in cfg.get("copy", [])]

    done: list[str] = []
    linked = []
    for rel in dict.fromkeys(links):
        if _link(ws, rel):
            linked.append(rel)
            done.append(f"link {rel}")
    copied = []
    for rel in dict.fromkeys(copies):
        if _copy(ws, rel):
            copied.append(rel)
            done.append(f"copy {rel}")
    for rel in linked + copied:
        if rel not in ws.excluded and not _ignored(ws.path, rel):
            ws.excluded.append(rel)
    (ws.path.parent / PROVISIONED).write_text(
        json.dumps({"linked": linked, "copied": copied, "excluded": ws.excluded}, indent=2))

    if setup:
        r = subprocess.run(setup, shell=True, cwd=ws.path, capture_output=True, text=True)
        if r.returncode != 0:
            tail = (r.stdout + r.stderr).strip()[-2000:]
            raise EnvBroken(f"setup `{setup}` exited {r.returncode}: {tail}")
        done.append(f"setup {setup}")
    return done


def remove(ws: Workspace) -> None:
    if ws.path.exists():
        _git(["worktree", "remove", "--force", str(ws.path)], ws.source)
    if _git_ok(["merge-base", "--is-ancestor", ws.branch, "HEAD"], ws.source):
        _git(["branch", "-d", ws.branch], ws.source)
