import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from adinverse_harness import paths, workspace
from tests.helpers import harness_home, make_repo


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True,
                          capture_output=True, text=True).stdout


def status(cwd: Path) -> str:
    return git(cwd, "status", "--porcelain", "--untracked-files=all")


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self._home = harness_home()
        self.home = self._home.__enter__()

    def tearDown(self):
        self._home.__exit__(None, None, None)

    def test_clean_repo_worktree_at_head(self):
        repo = make_repo({"a.txt": "a\n"})
        before = status(repo)
        ws = workspace.create(repo, "job1")
        head = git(repo, "rev-parse", "HEAD").strip()
        self.assertEqual(ws.base, head)
        self.assertEqual(ws.branch, "harness/job1")
        self.assertEqual(ws.path, paths.job_dir("job1") / "worktree")
        self.assertEqual(ws.source, repo.resolve())
        self.assertIn("harness/job1", git(repo, "branch", "--list", "harness/job1"))
        self.assertEqual((ws.path / "a.txt").read_text(), "a\n")
        self.assertEqual(status(repo), before)
        self.assertEqual(ws.head(), head)

    def test_dirty_tree_snapshot(self):
        repo = make_repo({"a.txt": "a\n", "gone.txt": "g\n", ".gitignore": "*.log\n"})
        (repo / "a.txt").write_text("changed\n")
        (repo / "tests").mkdir()
        (repo / "tests" / "test_new.py").write_text("def test(): pass\n")
        (repo / "my file.txt").write_text("spaced\n")
        script = repo / "run.sh"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)
        (repo / "noise.log").write_text("ignored\n")
        (repo / "gone.txt").unlink()
        before = status(repo)
        source_head = git(repo, "rev-parse", "HEAD").strip()

        ws = workspace.create(repo, "job2")

        self.assertNotEqual(ws.base, source_head)
        self.assertEqual(ws.head(), ws.base)
        self.assertEqual((ws.path / "a.txt").read_text(), "changed\n")
        self.assertTrue((ws.path / "tests" / "test_new.py").exists())
        self.assertEqual((ws.path / "my file.txt").read_text(), "spaced\n")
        self.assertTrue(os.stat(ws.path / "run.sh").st_mode & stat.S_IXUSR)
        self.assertFalse((ws.path / "gone.txt").exists())
        self.assertFalse((ws.path / "noise.log").exists())
        self.assertEqual(status(ws.path), "")
        self.assertIn("harness base: snapshot of uncommitted work",
                      git(ws.path, "log", "-1", "--format=%s"))
        self.assertEqual(status(repo), before)
        self.assertEqual(git(repo, "rev-parse", "HEAD").strip(), source_head)

    def test_create_never_writes_the_source_index(self):
        repo = make_repo({"a.txt": "a\n", "b.txt": "b\n"})
        (repo / "b.txt").write_text("changed\n")  # dirty, so the snapshot runs `git status`
        index = repo / ".git" / "index"
        old = index.stat().st_mtime_ns
        later = old + 5_000_000_000
        os.utime(repo / "a.txt", ns=(later, later))  # same content, stale stat: status would refresh
        before = index.read_bytes()
        workspace.create(repo, "jobi")
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(index.stat().st_mtime_ns, old)

    def test_run_from_subdir(self):
        repo = make_repo({"pkg/m.py": "x = 1\n"})
        ws = workspace.create(repo / "pkg", "job3")
        self.assertEqual(ws.subdir, "pkg")
        self.assertEqual(ws.cwd, ws.path / "pkg")
        self.assertTrue((ws.cwd / "m.py").exists())

    def test_not_a_repo_raises(self):
        d = Path(tempfile.mkdtemp(prefix="harness-norepo-"))
        try:
            with self.assertRaises(workspace.NotARepo):
                workspace.create(d, "job4")
        finally:
            shutil.rmtree(d)

    def test_two_jobs_same_repo(self):
        repo = make_repo({"a.txt": "a\n"})
        a = workspace.create(repo, paths.new_job_id() + "a")
        b = workspace.create(repo, paths.new_job_id() + "b")
        self.assertNotEqual(a.path, b.path)
        self.assertTrue(a.path.is_dir() and b.path.is_dir())
        self.assertNotEqual(a.branch, b.branch)

    def test_provision_links_nested_node_modules_once(self):
        repo = make_repo({".gitignore": "node_modules/\n", "package.json": "{}",
                          "apps/site/package.json": "{}"})
        (repo / "node_modules" / "x" / "node_modules" / "y").mkdir(parents=True)
        (repo / "apps" / "site" / "node_modules" / "z").mkdir(parents=True)
        ws = workspace.create(repo, "job6")
        done = workspace.provision(ws)
        links = sorted(e for e in done if e.startswith("link "))
        self.assertEqual(links, ["link apps/site/node_modules", "link node_modules"])
        for rel in ("node_modules", "apps/site/node_modules"):  # a real dir of links, one per entry
            self.assertTrue((ws.path / rel).is_dir() and not (ws.path / rel).is_symlink(), rel)
        self.assertTrue((ws.path / "node_modules" / "x").is_symlink())
        self.assertTrue((ws.path / "node_modules" / "x" / "node_modules" / "y").is_dir())
        # real node_modules dirs are matched by `node_modules/`, so .gitignore keeps them out (no explicit exclude)
        self.assertEqual(sorted(ws.excluded), [])
        self.assertIsNone(ws.commit("nothing"))
        self.assertNotIn("node_modules", ws.diff())

    def test_workspace_package_link_points_at_job_worktree(self):
        repo = make_repo({".gitignore": "node_modules/\n", "package.json": "{}", "packages/lib/index.js": "1\n"})
        (repo / "node_modules" / "@scope").mkdir(parents=True)
        os.symlink(Path("../../packages/lib"), repo / "node_modules" / "@scope" / "lib")
        (repo / "node_modules" / ".vite").mkdir()
        ws = workspace.create(repo, "jobws")
        workspace.provision(ws)
        link = ws.path / "node_modules" / "@scope" / "lib"
        self.assertEqual(Path(os.readlink(link)), ws.path / "packages" / "lib")
        self.assertFalse((ws.path / "node_modules" / ".vite").exists())

    def test_pnpm_monorepo_links_nested_node_modules_and_never_installs(self):
        link = ["node_modules", "apps/site/node_modules", "packages/lib/node_modules"]
        repo = make_repo({
            ".gitignore": "node_modules/\n", "package.json": "{}", "pnpm-lock.yaml": "",
            "apps/site/package.json": "{}", "packages/lib/package.json": "{}",
            ".adin/harness.json": json.dumps({"link": link}),
        })
        (repo / "node_modules" / ".pnpm" / "dep@1" / "node_modules" / "dep").mkdir(parents=True)
        for pkg in ("apps/site", "packages/lib"):
            nm = repo / pkg / "node_modules"
            nm.mkdir(parents=True)
            # pnpm: workspace package deps are symlinks into the root store
            os.symlink(repo / "node_modules" / ".pnpm" / "dep@1" / "node_modules" / "dep", nm / "dep")
        bindir = Path(tempfile.mkdtemp(prefix="harness-bin-"))
        marker = bindir / "pnpm-ran"
        stub = bindir / "pnpm"
        stub.write_text(f"#!/bin/sh\necho \"$@\" >> {marker}\n")
        stub.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)

        ws = workspace.create(repo, "jobpnpm")
        done = workspace.provision(ws)

        self.assertEqual(sorted(done), sorted(f"link {p}" for p in link))  # once each, no setup
        for rel in link:
            dst = ws.path / rel
            self.assertTrue(dst.is_dir() and not dst.is_symlink(), rel)
            for entry in (repo / rel).iterdir():
                self.assertEqual((dst / entry.name).resolve(), entry.resolve())
        self.assertTrue((ws.path / "apps" / "site" / "node_modules" / "dep").exists())
        self.assertFalse(marker.exists())  # pnpm was never run
        self.assertIsNone(ws.commit("nothing"))
        self.assertNotIn("node_modules", ws.diff())

    def test_provision_copies_env_and_runs_setup(self):
        repo = make_repo({".gitignore": ".env\n.adin/\nsetup-ran\n", "a.txt": "a\n"})
        (repo / ".env").write_text("SECRET=1\n")
        (repo / ".adin").mkdir()
        (repo / ".adin" / "harness.json").write_text(json.dumps({"setup": "touch setup-ran"}))
        ws = workspace.create(repo, "job7")
        done = workspace.provision(ws)
        env = ws.path / ".env"
        self.assertTrue(env.exists())
        self.assertFalse(env.is_symlink())
        self.assertEqual(env.read_text(), "SECRET=1\n")
        self.assertIn("copy .env", done)
        self.assertTrue((ws.path / "setup-ran").exists())
        self.assertFalse((repo / "setup-ran").exists())
        self.assertEqual(ws.excluded, [".adin"])  # symlink not matched by `.adin/`
        self.assertIsNone(ws.commit("nothing"))

        (repo / ".adin" / "harness.json").write_text(json.dumps({"setup": "exit 3"}))
        ws2 = workspace.create(repo, "job7b")
        with self.assertRaises(workspace.EnvBroken):
            workspace.provision(ws2)

    def test_setup_disables_dependency_links_unless_link_deps(self):
        repo = make_repo({".gitignore": "node_modules/\n.adin/\n", "package.json": "{}"})
        (repo / "node_modules" / "x").mkdir(parents=True)
        (repo / "keep").mkdir()
        (repo / ".adin").mkdir()
        cfg = repo / ".adin" / "harness.json"
        cfg.write_text(json.dumps({"setup": "true", "link": ["keep"]}))
        ws = workspace.create(repo, "job8")
        done = workspace.provision(ws)
        self.assertFalse((ws.path / "node_modules").is_symlink())
        self.assertNotIn("link node_modules", done)
        self.assertIn("link keep", done)  # explicit links still apply
        self.assertIn("link .adin", done)

        cfg.write_text(json.dumps({"setup": "true", "link_deps": True}))
        ws2 = workspace.create(repo, "job8b")
        self.assertIn("link node_modules", workspace.provision(ws2))
        self.assertTrue((ws2.path / "node_modules").is_dir())

    def test_provision_excludes_unignored_link_without_touching_source(self):
        repo = make_repo({".gitignore": ".adin/\n", "a.txt": "a\n"})
        (repo / "shared").mkdir()  # empty dir: not dirty, not ignored
        (repo / ".adin").mkdir()
        (repo / ".adin" / "harness.json").write_text(json.dumps({"link": ["shared"]}))
        exclude = repo / ".git" / "info" / "exclude"
        before = exclude.read_bytes() if exclude.exists() else None
        ws = workspace.create(repo, "job10")
        done = workspace.provision(ws)
        self.assertIn("link shared", done)
        self.assertTrue((ws.path / "shared").is_symlink())
        self.assertEqual(sorted(ws.excluded), [".adin", "shared"])
        self.assertEqual(sorted(workspace.read_excluded("job10")), [".adin", "shared"])
        after = exclude.read_bytes() if exclude.exists() else None
        self.assertEqual(after, before)

        (ws.path / "chunk.txt").write_text("chunk work\n")
        sha = ws.commit("chunk")
        self.assertIsNotNone(sha)
        files = git(ws.path, "show", "--name-only", "--format=", sha).split()
        self.assertEqual(files, ["chunk.txt"])
        self.assertNotIn("shared", ws.diff())
        self.assertIn("chunk work", ws.diff())

    def test_provision_never_writes_through_a_link_into_source(self):
        repo = make_repo({".gitignore": ".adin/\nconfig/\n", "a.txt": "a\n"})
        (repo / ".adin").mkdir()
        (repo / ".adin" / ".env.local").write_text("KEEP=1\n")
        (repo / "config").mkdir()
        (repo / "config" / ".env").write_text("KEEP=2\n")
        (repo / ".adin" / "harness.json").write_text(
            json.dumps({"link": ["config"], "copy": ["config/.env"]}))
        ws = workspace.create(repo, "job11")
        done = workspace.provision(ws)
        self.assertIn("link .adin", done)
        self.assertIn("link config", done)
        self.assertNotIn("copy .adin/.env.local", done)
        self.assertNotIn("copy config/.env", done)
        self.assertEqual((repo / ".adin" / ".env.local").read_text(), "KEEP=1\n")
        self.assertEqual((repo / "config" / ".env").read_text(), "KEEP=2\n")

    def test_harness_json_paths_must_stay_inside_repo(self):
        outside = Path(tempfile.mkdtemp(prefix="harness-outside-"))
        self.addCleanup(shutil.rmtree, outside)
        (outside / "x").write_text("secret\n")
        repo = make_repo({".gitignore": ".adin/\n", "a.txt": "a\n"})
        (repo / ".adin").mkdir()
        (repo / "escape").symlink_to(outside)
        bad = ["../" + outside.name + "/x", str(outside / "x"), "escape/x"]
        for i, entry in enumerate(bad):
            for key in ("link", "copy"):
                with self.subTest(entry=entry, key=key):
                    (repo / ".adin" / "harness.json").write_text(json.dumps({key: [entry]}))
                    ws = workspace.create(repo, f"job12-{i}-{key}")
                    with self.assertRaises(workspace.EnvBroken):
                        workspace.provision(ws)
                    self.assertEqual((outside / "x").read_text(), "secret\n")
                    self.assertFalse((ws.path.parent / outside.name).exists())

    def test_dirty_lists_changes_but_not_provisioned_paths(self):
        repo = make_repo({".gitignore": ".adin/\n", "a.txt": "a\n"})
        (repo / "shared").mkdir()
        (repo / ".adin").mkdir()
        (repo / ".adin" / "harness.json").write_text(json.dumps({"link": ["shared"]}))
        ws = workspace.create(repo, "jobd")
        workspace.provision(ws)
        self.assertIn("shared", ws.excluded)
        self.assertEqual(ws.dirty(), [])
        (ws.path / "a.txt").write_text("changed\n")
        (ws.path / "new.txt").write_text("n\n")
        self.assertEqual(sorted(ws.dirty()), ["a.txt", "new.txt"])

    def test_commit_and_diff(self):
        repo = make_repo({"a.txt": "a\n"})
        ws = workspace.create(repo, "job8")
        (ws.path / "new.txt").write_text("hello harness\n")
        sha = ws.commit("x")
        self.assertIsNotNone(sha)
        self.assertEqual(sha, ws.head())
        self.assertIn("hello harness", ws.diff())
        self.assertEqual(ws.commits_since(ws.base), [sha])
        self.assertIsNone(ws.commit("x"))
        (ws.path / "untracked.txt").write_text("not yet committed\n")
        self.assertIn("not yet committed", ws.diff())

    def test_rm_after_diff_leaves_clean_tree(self):
        repo = make_repo({"a.txt": "a\n"})
        ws = workspace.create(repo, "job8b")
        (ws.path / "untracked.txt").write_text("new\n")
        self.assertIn("new", ws.diff())
        self.assertEqual(ws.dirty(), ["untracked.txt"])
        (ws.path / "untracked.txt").unlink()
        self.assertEqual(ws.dirty(), [])

    def test_remove_keeps_unmerged_branch(self):
        repo = make_repo({"a.txt": "a\n"})
        ws = workspace.create(repo, "job9")
        (ws.path / "b.txt").write_text("b\n")
        ws.commit("b")
        workspace.remove(ws)
        self.assertFalse(ws.path.exists())
        self.assertIn("harness/job9", git(repo, "branch", "--list", "harness/job9"))

        ws2 = workspace.create(repo, "job9b")
        workspace.remove(ws2)
        self.assertEqual(git(repo, "branch", "--list", "harness/job9b"), "")


if __name__ == "__main__":
    unittest.main()
