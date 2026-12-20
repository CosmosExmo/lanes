import contextlib
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from lanelib import compat, worktrees


@unittest.skipUnless(shutil.which("git"), "git not on PATH")
class WorktreeCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lanes-worktrees-test-", dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.cache = self.tmp / "cache"
        self.worktrees = self.cache / "worktrees"
        self.worktrees.mkdir(parents=True)
        self.repo = self.tmp / "main checkout"
        self.repo.mkdir()
        blank = self.tmp / "empty gitconfig"
        blank.touch()
        home = self.tmp / "home"
        home.mkdir()
        env = {"HOME": str(home), "USERPROFILE": str(home), "GIT_CONFIG_GLOBAL": str(blank),
               "GIT_CONFIG_SYSTEM": str(blank), "GIT_ATTR_NOSYSTEM": "1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "EMAIL"):
            os.environ.pop(key, None)
        tmp_patcher = mock.patch.object(tempfile, "tempdir", temp.name)
        tmp_patcher.start()
        self.addCleanup(tmp_patcher.stop)
        self.git(self.repo, "init", "--initial-branch=main")
        self.git(self.repo, "config", "user.name", "Lanes Test")
        self.git(self.repo, "config", "user.email", "lanes@example.invalid")
        self.git(self.repo, "config", "core.autocrlf", "false")
        self.base = self.save(self.repo, "shared.txt", "base\n")

    def git(self, wt, *args):
        proc = subprocess.run(["git", "-C", str(wt), *args], stdin=subprocess.DEVNULL, capture_output=True,
                              check=True, timeout=30)
        return proc.stdout.decode().rstrip("\n")

    def save(self, wt, path, content):
        (wt / path).write_text(content, encoding="utf-8")
        self.git(wt, "add", "-A")
        self.git(wt, "commit", "-m", f"change {path}")
        return self.git(wt, "rev-parse", "HEAD")

    def lane(self, name, directory=None):
        wt = (directory or self.worktrees) / name
        self.git(self.repo, "worktree", "add", "-b", f"lanes/{name}", str(wt), "HEAD")
        return wt

    def job(self, wt, status="done", jid=None):
        return {"job": jid or wt.name, "status": status, "worktree": str(wt), "branch": f"lanes/{wt.name}"}

    def pinned_job(self, wt):
        return dict(self.job(wt), repo=str(self.repo), gitdir=worktrees.admin_dir(wt))

    def replace_gitfile(self, wt, data):
        pointer = wt / ".git"
        pointer.unlink()
        pointer.write_bytes(data)

    def hook(self, wt, name, extra=""):
        hook = wt / ".husky" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(f"#!/bin/sh\necho ran > hook-ran\n{extra}".encode())
        hook.chmod(0o755)

    def test_ensure_exclude_is_shared_and_idempotent(self):
        first, second = self.lane("first"), self.lane("second")
        exclude = Path(self.git(self.repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
        exclude.write_bytes(b"first-pattern\r\nlast-pattern")
        with ThreadPoolExecutor(4) as workers:
            list(workers.map(worktrees.ensure_exclude, [first, second] * 4))
        self.assertEqual(exclude.read_bytes(), b"first-pattern\r\nlast-pattern\r\n.lanes/\r\n")

    def test_ensure_exclude_refuses_links_in_shared_metadata(self):
        wt = self.lane("exclude-link")
        gitdir = worktrees.admin_dir(wt)
        info = self.repo / ".git" / "info"
        outside = self.tmp / "outside-info"
        outside.mkdir()
        (info / "exclude").unlink()
        compat.make_dir_link(info / "exclude", outside)
        with self.assertRaisesRegex(OSError, "info/exclude is a link"):
            worktrees.ensure_exclude(wt, gitdir=gitdir)
        compat.remove_link(info / "exclude")
        info.rmdir()
        compat.make_dir_link(info, outside)
        with self.assertRaisesRegex(OSError, "info/exclude is a link"):
            worktrees.ensure_exclude(wt, gitdir=gitdir)
        self.assertEqual(list(outside.iterdir()), [])

    def test_commit_and_no_changes(self):
        wt = self.lane("commit")
        self.assertEqual(worktrees.commit(wt, "empty"), {"committed": None, "error": None, "files": 0})
        (wt / worktrees.EXCLUDE).mkdir()
        (wt / worktrees.EXCLUDE / "scratch").write_text("local state")
        (wt / "new file.txt").write_text("new\n")
        (wt / "shared.txt").unlink()
        result = worktrees.commit(wt, "lane changes")
        self.assertEqual(result, {"committed": self.git(wt, "rev-parse", "HEAD"), "error": None, "files": 2})
        self.assertEqual(self.git(wt, "show", "--format=", "--name-only", "HEAD"), "new file.txt\nshared.txt")
        self.assertEqual(self.git(wt, "log", "-1", "--format=%an <%ae>"), "Lanes Test <lanes@example.invalid>")
        self.assertEqual(worktrees.commit(wt, "scratch only"), {"committed": None, "error": None, "files": 0})

    def test_commit_disables_configured_hooks(self):
        wt = self.lane("hooks")
        self.hook(wt, "pre-commit", "exit 1\n")
        self.hook(wt, "post-commit")  # --no-verify alone does not suppress this hook.
        self.hook(wt, "post-index-change")
        self.git(self.repo, "config", "core.hooksPath", ".husky")
        result = worktrees.commit(wt, "worker-edited hooks")
        self.assertIsNone(result["error"])
        self.assertEqual(result["files"], 3)
        self.assertFalse((wt / "hook-ran").exists())

    def test_commit_reports_missing_identity(self):
        wt = self.lane("no-identity")
        self.git(self.repo, "config", "--unset", "user.name")
        self.git(self.repo, "config", "--unset", "user.email")
        self.git(self.repo, "config", "user.useConfigOnly", "true")
        (wt / "change.txt").write_text("change\n")
        self.assertEqual(worktrees.commit(wt, "unsigned identity"), {
            "committed": None, "error": "no git identity (set user.name/user.email)", "files": 1,
        })
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), self.base)

    def test_commit_reports_git_failures(self):
        wt = self.lane("failures")
        gitdir = worktrees.admin_dir(wt)
        with mock.patch.object(worktrees.compat, "wait", side_effect=subprocess.TimeoutExpired("git", 60)):
            result = worktrees.commit(wt, "timed out", gitdir=gitdir)
        self.assertEqual(result, {"committed": None, "error": "timeout", "files": 0})
        error = "e" * 300 + "\nremaining diagnostics"
        with mock.patch.object(worktrees, "_git", return_value=subprocess.CompletedProcess([], 1, "", error)):
            result = worktrees.commit(wt, "failed", gitdir=gitdir)
        self.assertEqual(result, {"committed": None, "error": "e" * 200, "files": 0})

    def test_pinned_git_ignores_replaced_pointer_and_legacy_rejects_it(self):
        wt = self.lane("spoofed")
        gitdir = worktrees.admin_dir(wt)
        self.assertEqual(Path(gitdir), self.repo / ".git" / "worktrees" / wt.name)
        fake = wt / "local"
        fake.mkdir()
        self.git(fake, "init")
        marker = self.tmp / "config-ran"
        command = f"echo ran > {shlex.quote(marker.as_posix())}; cat"
        self.git(fake, "config", "core.fsmonitor", command)
        self.git(fake, "config", "filter.x.clean", command)
        (wt / ".gitattributes").write_text("*.txt filter=x\n")
        (wt / ".gitignore").write_text("/local/\n")
        (wt / "new.txt").touch()
        self.replace_gitfile(wt, f"gitdir: {fake.as_posix()}/.git\n".encode())

        for command in (("status", "--porcelain"), ("diff", "HEAD"),
                        ("ls-files", "-o", "--exclude-standard", "-z"), ("rev-parse", "HEAD")):
            result = worktrees.run(wt, *command, gitdir=gitdir)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), self.base)
        self.assertIsNone(worktrees.commit(wt, "pinned commit", gitdir=gitdir)["error"])
        with self.assertRaises(OSError):
            worktrees.run(wt, "status", "--porcelain")
        self.assertFalse(marker.exists())

    def test_legacy_admin_dir_rejects_add_dirs_and_wrong_backlink(self):
        wt, other = self.lane("legacy"), self.lane("other")
        gitdir = worktrees.admin_dir(wt)
        with self.assertRaisesRegex(OSError, "worker-writable"):
            worktrees.run(wt, "status", untrusted=(Path(gitdir).parent,))
        rows = worktrees.gc(self.cache, [dict(self.job(wt), add_dirs=[str(Path(gitdir).parent)])], unmerged=True)
        self.assertEqual(rows[0]["action"], "kept")
        self.assertIn("worker-writable", rows[0]["error"])
        self.replace_gitfile(wt, (other / ".git").read_bytes())
        with self.assertRaisesRegex(OSError, "point back"):
            worktrees.admin_dir(wt)

    def test_deleted_dotgit_never_uses_outer_repo(self):
        wt = self.lane("inside", directory=self.repo)
        gitdir = worktrees.admin_dir(wt)
        (wt / ".git").unlink()
        (wt / "new.txt").touch()
        self.assertEqual(self.git(wt, "rev-parse", "--show-toplevel"), self.repo.as_posix())
        with self.assertRaises(OSError):
            worktrees.run(wt, "add", "-A")
        self.assertIsNone(worktrees.commit(wt, "legacy")["committed"])
        self.assertIsNone(worktrees.commit(wt, "pinned", gitdir=gitdir)["error"])
        self.assertEqual(self.git(self.repo, "diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_run_sets_ceiling_and_disables_diff_drivers(self):
        wt = self.lane("diff")
        gitdir = worktrees.admin_dir(wt)
        marker = self.tmp / "diff-ran"
        command = f"echo ran > {shlex.quote(marker.as_posix())}; cat"
        self.save(wt, ".gitattributes", "*.txt diff=x\n")
        self.git(self.repo, "config", "diff.x.command", command)
        self.git(self.repo, "config", "diff.x.textconv", command)
        (wt / "shared.txt").write_text("changed\n")
        with mock.patch.object(compat, "popen_group", wraps=compat.popen_group) as popen:
            result = worktrees.run(wt, "diff", "HEAD", gitdir=gitdir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("+changed", result.stdout)
        self.assertFalse(marker.exists())
        self.assertEqual(popen.call_args.kwargs["env"]["GIT_CEILING_DIRECTORIES"], str(wt.parent))

    def test_pinned_git_ignores_worker_submodule_filters(self):
        seed = self.tmp / "seed"
        seed.mkdir()
        self.git(seed, "init")
        self.git(seed, "config", "user.name", "Nested")
        self.git(seed, "config", "user.email", "nested@example.invalid")
        (seed / ".gitattributes").write_text("* filter=x\n")
        sub_head = self.save(seed, "file.txt", "original\n")
        self.git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{sub_head},sub")
        self.git(self.repo, "commit", "-m", "track submodule")

        wt = self.lane("submodules")
        gitdir = worktrees.admin_dir(wt)
        sub = wt / "sub"
        shutil.copytree(seed, sub, dirs_exist_ok=True)
        marker = self.tmp / "filter-ran"
        self.git(sub, "config", "filter.x.clean", f"echo ran > {shlex.quote(marker.as_posix())}; cat")
        self.git(sub, "config", "filter.x.required", "true")
        (sub / "file.txt").write_text("worker content\n")
        (wt / "lane.txt").touch()

        status = worktrees.run(wt, "status", "--porcelain", "--ignore-submodules=none", gitdir=gitdir)
        self.assertEqual((status.returncode, status.stdout.splitlines()), (0, ["?? lane.txt"]))
        self.assertFalse(marker.exists())
        diff = worktrees.run(wt, "diff", "HEAD", "--ignore-submodules=none", "--", "sub", gitdir=gitdir)
        self.assertEqual((diff.returncode, diff.stdout), (0, ""))
        self.assertFalse(marker.exists())
        self.assertEqual(worktrees.info(wt, gitdir=gitdir)["dirty_files"], ["lane.txt"])
        self.assertFalse(marker.exists())
        compat.make_dir_link(sub / "nested-link", self.tmp / "home")
        with mock.patch.dict(os.environ, {"GIT_LITERAL_PATHSPECS": "1"}):
            saved = worktrees.commit(wt, "save lane", gitdir=gitdir)
        self.assertIsNone(saved["error"])
        self.assertEqual(saved["files"], 1)
        self.assertFalse(marker.exists())

    def test_commit_respects_repo_signing_configuration(self):
        wt = self.lane("signing")
        self.git(self.repo, "config", "commit.gpgSign", "true")
        self.git(self.repo, "config", "gpg.program", (self.tmp / "missing-signer").as_posix())
        (wt / "shared.txt").write_text("changed\n")
        result = worktrees.commit(wt, "signed")
        self.assertIsNone(result["committed"])
        self.assertIn("missing-signer", result["error"])

    def test_links_refused_and_removal_leaves_target_intact(self):
        wt = self.lane("links")
        target = self.tmp / "target"
        child = wt / "child"
        target.mkdir()
        child.mkdir()
        marker = target / "marker"
        marker.write_text("preserve")
        compat.make_dir_link(child / "redirect", target)
        compat.make_dir_link(target / "hidden", child)
        self.assertEqual(worktrees.links(wt), ["child/redirect"])
        self.assertEqual(worktrees.commit(wt, "unsafe"), {
            "committed": None, "files": 0, "error": "worktree has a link: child/redirect",
        })
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), self.base)
        worktrees._remove(self.repo / ".git", self.worktrees, wt, worktrees.admin_dir(wt))
        self.assertFalse(wt.exists())
        self.assertEqual(marker.read_text(), "preserve")

    def test_commit_allows_ignored_links_but_denies_tracked_paths_replaced_with_links(self):
        wt = self.lane("ignored-links")
        (wt / ".gitignore").write_text("node_modules/\n/shared.txt\n")
        modules = wt / "node_modules"
        modules.mkdir()
        compat.make_dir_link(modules / ".bin", self.tmp / "home")
        self.assertEqual(worktrees.links(wt), ["node_modules/.bin"])
        result = worktrees.commit(wt, "ignored link")
        self.assertIsNone(result["error"])
        self.assertEqual(result["files"], 1)
        self.assertNotIn("node_modules", self.git(wt, "ls-files"))

        (wt / "shared.txt").unlink()
        compat.make_dir_link(wt / "shared.txt", self.tmp / "home")
        self.assertEqual(worktrees.commit(wt, "replace tracked file")["error"], "worktree has a link: shared.txt")

    def test_commit_allows_only_the_head_target_of_a_tracked_symlink(self):
        # Stage a symlink with core.symlinks=false so this also runs on Windows without symlink privileges.
        self.git(self.repo, "config", "core.symlinks", "false")
        link = self.repo / "tracked-link"
        link.write_bytes(b"shared.txt")
        oid = self.git(self.repo, "hash-object", "-w", link.name)
        self.git(self.repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},{link.name}")
        self.git(self.repo, "commit", "-m", "track symlink")
        wt = self.lane("tracked-link")
        link = wt / link.name
        with contextlib.ExitStack() as stack:
            if compat.WINDOWS:
                is_symlink = Path.is_symlink
                readlink = os.readlink
                stack.enter_context(mock.patch.object(Path, "is_symlink", lambda p: p == link or is_symlink(p)))
                stack.enter_context(mock.patch.object(os, "readlink", lambda p, *a, **kw:
                                                      link.read_text() if p == link else readlink(p, *a, **kw)))
            else:
                self.git(self.repo, "config", "core.symlinks", "true")
                link.unlink()
                link.symlink_to("shared.txt")
            (wt / "ordinary").touch()
            result = worktrees.commit(wt, "same target")
            self.assertIsNone(result["error"])
            self.assertEqual(result["files"], 1)
            link.unlink()
            if compat.WINDOWS:
                link.write_bytes(b"ordinary")
            else:
                link.symlink_to("ordinary")
            self.assertEqual(worktrees.commit(wt, "different target")["error"],
                             "worktree has a link: tracked-link")

    def test_commit_unstages_new_gitlink_but_allows_existing_gitlink_updates(self):
        wt = self.lane("nested")
        nested = wt / "nested repo"
        nested.mkdir()
        self.git(nested, "init")
        self.git(nested, "config", "user.name", "Nested")
        self.git(nested, "config", "user.email", "nested@example.invalid")
        self.save(nested, "file", "initial")
        (wt / "ordinary").touch()
        result = worktrees.commit(wt, "nested")
        self.assertEqual(result, {"committed": None, "files": 0,
                                  "error": "nested git repository at nested repo; not committed"})
        self.assertEqual(self.git(wt, "diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), self.base)
        (wt / "ordinary").unlink()
        self.git(wt, "add", "nested repo")
        self.git(wt, "commit", "-m", "track the nested repo as a gitlink")
        sub_head = self.save(nested, "file", "next")
        result = worktrees.commit(wt, "update gitlink")
        self.assertIsNone(result["error"])
        self.assertEqual(result["files"], 1)
        self.assertEqual(self.git(wt, "rev-parse", "HEAD:nested repo"), sub_head)

    def test_timeout_cleans_only_a_new_index_lock(self):
        wt = self.lane("locks")
        gitdir = worktrees.admin_dir(wt)
        lock = Path(gitdir) / "index.lock"
        lock.touch()
        old = time.time() - 60
        os.utime(lock, (old, old))

        def timeout(proc, seconds):
            self.assertEqual(seconds, 0.25)
            raise subprocess.TimeoutExpired(proc.args, seconds)

        with mock.patch.object(compat, "wait", side_effect=timeout):
            result = worktrees.run(wt, "status", gitdir=gitdir, timeout=0.25)
        self.assertEqual((result.returncode, result.stderr), (124, "timeout"))
        self.assertTrue(lock.is_file())

        def fresh_lock(proc, seconds):
            now = time.time() + 1
            os.utime(lock, (now, now))
            timeout(proc, seconds)

        with mock.patch.object(compat, "wait", side_effect=fresh_lock):
            result = worktrees.run(wt, "status", gitdir=gitdir, timeout=0.25)
        self.assertEqual((result.returncode, result.stderr), (124, "timeout"))
        self.assertTrue(lock.is_file())
        lock.unlink()

        def backdated_new_lock(proc, seconds):
            lock.touch()
            os.utime(lock, (old, old))
            timeout(proc, seconds)

        with mock.patch.object(compat, "wait", side_effect=backdated_new_lock):
            result = worktrees.run(wt, "status", gitdir=gitdir, timeout=0.25)
        self.assertEqual((result.returncode, result.stderr), (124, "timeout"))  # a read never takes the lock:
        self.assertTrue(lock.exists())  # one that appeared meanwhile belongs to someone else's git
        lock.unlink()

        with mock.patch.object(compat, "wait", side_effect=backdated_new_lock):
            result = worktrees.run(wt, "add", "-A", gitdir=gitdir, timeout=0.25)
        self.assertEqual((result.returncode, result.stderr), (124, "timeout; removed index.lock"))
        self.assertFalse(lock.exists())

    def test_add_commit_and_merge_use_long_timeout(self):
        wt = self.lane("long")
        gitdir = worktrees.admin_dir(wt)
        (wt / "lane.txt").touch()
        self.save(self.repo, "main.txt", "incoming\n")
        with mock.patch.object(worktrees, "_git", wraps=worktrees._git) as git:
            self.assertIsNone(worktrees.commit(wt, "long", gitdir=gitdir)["error"])
            self.assertTrue(worktrees.sync(wt, "main", gitdir=gitdir)["ok"])
        waits = {call.args[1]: call.kwargs.get("timeout") for call in git.call_args_list}
        self.assertEqual({op: waits[op] for op in ("add", "commit", "merge")}, dict.fromkeys(("add", "commit", "merge"), 300))

    def test_info_reports_revisions_and_sorted_paths(self):
        wt = self.lane("info")
        head = self.save(wt, "old name.txt", "rename me\n")
        self.git(wt, "mv", "old name.txt", "new name.txt")
        (wt / "nested").mkdir()
        (wt / "nested" / "bir şapka.txt").touch()
        (wt / "shared.txt").write_text("dirty\n")
        self.assertEqual(worktrees.info(wt, "main"), {
            "worktree": str(wt), "branch": "lanes/info", "base": "main", "head": head,
            "ahead": 1, "dirty_files": ["nested/bir şapka.txt", "new name.txt", "shared.txt"],
        })
        self.assertIsNone(worktrees.info(wt)["ahead"])
        self.assertEqual(worktrees.info(self.tmp / "missing"), dict.fromkeys(
            ("worktree", "branch", "base", "head", "ahead", "dirty_files")))

    def test_info_limits_paths_after_sorting(self):
        wt = self.lane("many")
        for i in reversed(range(205)):
            (wt / f"{i:03}.txt").touch()
        self.assertEqual(worktrees.info(wt)["dirty_files"], [f"{i:03}.txt" for i in range(200)])

    def test_sync_clean_merge_disables_hooks(self):
        wt = self.lane("sync")
        self.hook(wt, "post-merge")
        lane_head = self.save(wt, "lane.txt", "lane\n")
        main_head = self.save(self.repo, "main.txt", "main\n")
        self.git(self.repo, "config", "core.hooksPath", ".husky")
        self.git(self.repo, "tag", "incoming")
        result = worktrees.sync(wt, "incoming")
        head = self.git(wt, "rev-parse", "HEAD")
        self.assertEqual(result, {"ok": True, "head": head, "error": None, "conflicts": []})
        self.assertEqual(self.git(wt, "show", "-s", "--format=%P", head).split(), [lane_head, main_head])
        self.assertFalse((wt / "hook-ran").exists())

    def test_sync_refuses_dirty_and_unknown_revisions(self):
        wt = self.lane("dirty")
        path = wt / "untracked"
        path.touch()
        self.assertEqual(worktrees.sync(wt, "main"), {
            "ok": False, "head": self.base, "error": "worktree is dirty", "conflicts": [],
        })
        path.unlink()
        result = worktrees.sync(wt, "--invalid-revision")
        self.assertFalse(result["ok"])
        self.assertEqual(result["head"], self.base)
        self.assertTrue(result["error"])

    def test_sync_aborts_conflict(self):
        wt = self.lane("conflict")
        head = self.save(wt, "shared.txt", "lane version\n")
        self.save(self.repo, "shared.txt", "main version\n")
        result = worktrees.sync(wt, "main")
        self.assertEqual(result, {"ok": False, "head": head, "error": "merge conflicts", "conflicts": ["shared.txt"]})
        self.assertEqual(self.git(wt, "status", "--porcelain"), "")
        self.assertEqual(self.git(wt, "rev-parse", "HEAD"), head)
        self.assertEqual((wt / "shared.txt").read_text(), "lane version\n")

    def test_merged_by_ancestry_but_empty_branch_does_not_count(self):
        empty, landed = self.lane("empty"), self.lane("landed")
        self.save(landed, "landed.txt", "landed\n")
        self.git(self.repo, "merge", "--ff-only", "lanes/landed")
        self.assertTrue(worktrees.merged("lanes/landed", "main", self.repo))
        self.assertFalse(worktrees.merged(f"lanes/{empty.name}", "main", self.repo))
        self.assertFalse(worktrees.merged("lanes/missing", "main", self.repo))

    def test_merged_by_cherry_equivalence(self):
        wt = self.lane("cherry")
        first = self.save(wt, "first.txt", "lane\n")
        second = self.save(wt, "second.txt", "lane\n")
        self.save(self.repo, "different.txt", "main\n")
        self.git(self.repo, "cherry-pick", first)
        self.assertFalse(worktrees.merged("lanes/cherry", "main", self.repo))
        self.git(self.repo, "cherry-pick", second)
        self.assertTrue(worktrees.merged("lanes/cherry", "main", self.repo))

    def test_gc_groups_resumes_and_keeps_worktrees_with_running_jobs(self):
        landed, waiting, running = (self.lane(name) for name in ("landed", "waiting", "running"))
        self.save(landed, "landed.txt", "landed\n")
        self.save(waiting, "waiting.txt", "waiting\n")
        self.save(running, "running.txt", "running\n")
        self.git(self.repo, "merge", "--ff-only", "lanes/landed")
        jobs = [self.job(landed), self.job(waiting), self.job(running), self.job(landed, jid="landed-resume"),
                self.job(running, status="running", jid="running-resume")]
        rows = worktrees.gc(self.cache, jobs)
        self.assertEqual(rows, [
            {"worktree": str(landed), "branch": "lanes/landed", "jobs": ["landed", "landed-resume"],
             "action": "removed:merged", "outcome": "used", "error": None},
            {"worktree": str(waiting), "branch": "lanes/waiting", "jobs": ["waiting"],
             "action": "kept", "outcome": None, "error": None},
            {"worktree": str(running), "branch": "lanes/running", "jobs": ["running", "running-resume"],
             "action": "kept", "outcome": None, "error": None},
        ])
        self.assertFalse(landed.exists())
        self.assertTrue(waiting.is_dir())
        self.assertTrue(running.is_dir())
        self.assertNotIn("lanes/landed", self.git(self.repo, "branch", "--format=%(refname:short)").splitlines())

    def test_gc_dry_run_and_unmerged_override(self):
        wt = self.lane("discard")
        self.save(wt, "discard.txt", "discard\n")
        self.git(self.repo, "tag", "target")
        listing = self.git(self.repo, "worktree", "list", "--porcelain")
        branches = self.git(self.repo, "branch", "--format=%(refname:short)")
        self.assertEqual(worktrees.gc(self.cache, [self.job(wt)], dry_run=True)[0]["action"], "kept")
        preview = worktrees.gc(self.cache, [self.job(wt)], target="target", unmerged=True, dry_run=True)
        self.assertEqual((preview[0]["action"], preview[0]["outcome"], preview[0]["error"]),
                         ("removed:unmerged", "wasted", None))
        self.assertTrue(wt.is_dir())
        self.assertEqual(self.git(self.repo, "worktree", "list", "--porcelain"), listing)
        self.assertEqual(self.git(self.repo, "branch", "--format=%(refname:short)"), branches)
        self.assertEqual(worktrees.gc(self.cache, [self.job(wt)], target="target", unmerged=True), preview)
        self.assertFalse(wt.exists())

    def test_gc_ignores_outside_paths(self):
        outsider = self.lane("outside", directory=self.tmp)
        sibling = self.cache / "worktrees-other"
        sibling.mkdir()
        prefix = self.lane("prefix", directory=sibling)
        dotdot = self.worktrees / ".." / sibling.name / prefix.name
        jobs = [self.job(outsider), dict(self.job(prefix), worktree=str(dotdot))]
        with mock.patch.object(worktrees, "_git", side_effect=AssertionError("outside Git call")):
            self.assertEqual(worktrees.gc(self.cache, jobs, unmerged=True), [])
        self.assertTrue(outsider.is_dir())
        self.assertTrue(prefix.is_dir())

    def test_gc_ignores_links_to_outside_paths(self):
        outsider = self.lane("outside", directory=self.tmp)
        link = self.worktrees / "alias"
        compat.make_dir_link(link, outsider)
        self.assertEqual(worktrees.gc(self.cache, [self.job(link)], unmerged=True), [])
        self.assertTrue(outsider.is_dir())

    def test_gc_removes_worktree_recorded_under_symlinked_cache(self):
        alias = self.tmp / "cache-alias"
        compat.make_dir_link(alias, self.cache)
        wt = self.lane("aliased", directory=alias / "worktrees")
        rows = worktrees.gc(alias, [self.job(wt)], unmerged=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["worktree"], rows[0]["action"], rows[0]["error"]),
                         (str(self.worktrees / wt.name), "removed:unmerged", None))
        self.assertFalse(wt.exists())

    def test_gc_skips_a_worktree_that_is_already_gone(self):
        path = self.worktrees / "missing"  # removed by an earlier gc or by hand: no row, no error, no git
        with mock.patch.object(worktrees, "_invoke", side_effect=AssertionError("unexpected Git call")):
            self.assertEqual(worktrees.gc(self.cache, [self.job(path)], unmerged=True), [])

    def test_remove_deletes_readonly_leftovers_and_prunes_remaining_registration(self):
        wt = self.lane("registered-leftovers")
        gitdir = Path(worktrees.admin_dir(wt))
        original_git = worktrees._invoke

        def leave_registered(repo, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                directory = wt / "readonly-dir"
                directory.mkdir()
                file = directory / "readonly-file"
                file.touch()
                if compat.WINDOWS:
                    file.chmod(stat.S_IREAD)
                else:
                    directory.chmod(stat.S_IREAD | stat.S_IEXEC)
                self.assertTrue(gitdir.is_dir())
                return subprocess.CompletedProcess(args, 1, "", "error: failed to delete worktree")
            return original_git(repo, *args, **kwargs)

        with mock.patch.object(worktrees, "_invoke", side_effect=leave_registered):
            worktrees._remove(self.repo / ".git", self.worktrees, wt, str(gitdir))
        self.assertFalse(wt.exists())
        self.assertFalse(gitdir.exists())

    def test_gc_removes_leftovers_without_descending_into_links(self):
        original_git = worktrees._invoke
        wt = self.lane("leftovers")
        target = self.tmp / "leftover-target"
        target.mkdir()
        marker = target / "marker"
        marker.touch()

        def leave_file(repo, *args, **kwargs):
            result = original_git(repo, *args, **kwargs)
            if args[:2] == ("worktree", "remove") and result.returncode == 0:
                directory = wt / "readonly-dir"
                directory.mkdir(parents=True)
                file = directory / "readonly-file"
                file.touch()
                compat.make_dir_link(directory / "link", target)
                file.chmod(stat.S_IREAD)
                if not compat.WINDOWS:
                    directory.chmod(stat.S_IREAD)
                return subprocess.CompletedProcess(args, 1, "", "failed to delete")
            return result

        with mock.patch.object(worktrees, "_invoke", side_effect=leave_file):
            rows = worktrees.gc(self.cache, [self.job(wt)], unmerged=True)
        self.assertEqual(rows[0]["action"], "removed:unmerged")
        self.assertIsNone(rows[0]["error"])
        self.assertFalse(wt.exists())
        self.assertTrue(marker.is_file())

    def test_gc_uses_pinned_metadata_and_keeps_merged_dirty_worktree(self):
        wt = self.lane("merged-pinned")
        meta = self.pinned_job(wt)
        self.save(wt, "landed.txt", "lane\n")
        self.git(self.repo, "merge", "--ff-only", meta["branch"])
        self.replace_gitfile(wt, b"invalid gitfile\n")
        self.assertEqual(worktrees.main_branch(wt, repo=self.repo), "main")
        self.assertEqual(worktrees.main_branch(wt, gitdir=meta["gitdir"]), "main")
        dirty = wt / "dirty"
        dirty.touch()
        row = worktrees.gc(self.cache, [meta], unmerged=True)[0]
        self.assertEqual(row["action"], "kept")
        self.assertIn("uncommitted changes", row["error"])
        dirty.unlink()
        row = worktrees.gc(self.cache, [meta])[0]
        self.assertEqual((row["action"], row["error"]), ("removed:merged", None))
        self.assertFalse(wt.exists())

    def test_gc_keeps_a_worktree_whose_registration_is_gone(self):
        wt = self.lane("unregistered")
        meta = self.pinned_job(wt)
        saved = self.tmp / "saved"
        wt.rename(saved)
        self.git(self.repo, "worktree", "prune", "--expire", "now")
        saved.rename(wt)
        self.assertFalse(Path(meta["gitdir"]).exists())
        (wt / "draft.txt").write_text("may be the only copy", encoding="utf-8")
        row = worktrees.gc(self.cache, [meta], unmerged=True)[0]
        # cleanliness cannot be checked without the admin dir: keep it rather than guess (final review)
        self.assertEqual(row["action"], "kept")
        self.assertTrue(row["error"])  # kept for a stated reason (no registration, cannot verify)
        self.assertTrue((wt / "draft.txt").exists())


    # ---- third review round: lead branch as gc target, populated submodules

    def test_gc_target_is_the_branch_of_the_recorded_lead_checkout(self):
        lead = self.tmp / "lead"
        self.git(self.repo, "worktree", "add", "-b", "feature", str(lead), "HEAD")
        wt = self.lane("into-feature")
        self.save(wt, "f.txt", "x")
        self.git(lead, "merge", "-q", "--no-edit", f"lanes/{wt.name}")  # merged into feature, not into main
        job = dict(self.job(wt), repo=str(lead), gitdir=worktrees.admin_dir(wt))
        row, = worktrees.gc(self.cache, [job])
        self.assertEqual((row["action"], row["outcome"]), ("removed:merged", "used"))

    def test_gc_keeps_a_merged_worktree_with_a_populated_submodule(self):
        wt = self.lane("with-sub")
        self.save(wt, "f.txt", "x")
        sub = wt / "sub"
        sub.mkdir()
        self.git(sub, "init", "-q")
        (sub / "a").write_text("work only here")
        self.git(sub, "add", "a")
        self.git(sub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s")
        self.git(wt, "update-index", "--add", "--cacheinfo", f"160000,{self.git(sub, 'rev-parse', 'HEAD')},sub")
        self.git(wt, "commit", "-qm", "add gitlink")
        self.git(self.repo, "merge", "-q", "--no-edit", f"lanes/{wt.name}")
        row, = worktrees.gc(self.cache, [self.pinned_job(wt)])
        self.assertEqual(row["action"], "kept")
        self.assertIn("sub", row["error"])  # the submodule check or the nested-repo scan, whichever comes first
        self.assertTrue((sub / "a").exists())

    # ---- final review: gc only deletes work that is provably elsewhere

    def test_gc_does_not_take_a_whitespace_variant_for_the_lane_change(self):
        wt = self.lane("ws")
        self.save(wt, "v.py", "x = 'a b'\n")
        (self.repo / "v.py").write_text("x = 'ab'\n", encoding="utf-8")  # git cherry would call these equal
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "independent change")
        row, = worktrees.gc(self.cache, [self.pinned_job(wt)])
        self.assertEqual(row["action"], "kept")
        self.assertTrue(wt.exists())

    def test_gc_detects_a_squash_merge(self):
        wt = self.lane("squashed")
        self.save(wt, "a.txt", "one\n")
        self.save(wt, "b.txt", "two\n")
        self.git(self.repo, "merge", "-q", "--squash", f"lanes/{wt.name}")
        self.git(self.repo, "commit", "-qm", "squash")
        row, = worktrees.gc(self.cache, [self.pinned_job(wt)])
        self.assertEqual((row["action"], row["outcome"]), ("removed:merged", "used"))

    def test_gc_unmerged_keeps_uncommitted_work(self):
        wt = self.lane("dirty-unmerged")
        (wt / "draft.txt").write_text("only copy", encoding="utf-8")
        row, = worktrees.gc(self.cache, [self.pinned_job(wt)], unmerged=True)
        self.assertEqual(row["action"], "kept")
        self.assertIn("uncommitted", row["error"])
        self.assertTrue((wt / "draft.txt").exists())

    def test_gc_keeps_a_nested_repository_in_an_ignored_dir(self):
        wt = self.lane("nested-ignored")
        self.save(wt, ".gitignore", "vendor/\n")
        self.git(self.repo, "merge", "-q", "--no-edit", f"lanes/{wt.name}")
        nested = wt / "vendor" / "lib"
        nested.mkdir(parents=True)
        self.git(nested, "init", "-q")
        row, = worktrees.gc(self.cache, [self.pinned_job(wt)])
        self.assertEqual(row["action"], "kept")
        self.assertIn("nested git repository", row["error"])
        self.assertTrue(nested.exists())


    def test_landed_counts_submodule_pointer_changes(self):
        wt = self.lane("gitlink")
        sha = self.git(self.repo, "rev-parse", "HEAD")
        (wt / "f.txt").write_text("x", encoding="utf-8")
        self.git(wt, "add", "f.txt")
        self.git(wt, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
        self.git(wt, "commit", "-qm", "file and pointer")
        (self.repo / "f.txt").write_text("x", encoding="utf-8")  # the target takes the file only
        self.git(self.repo, "add", "f.txt")
        self.git(self.repo, "commit", "-qm", "file only")
        self.assertFalse(worktrees.merged(f"lanes/{wt.name}", "main", self.repo))

    def test_gc_refuses_an_alias_of_the_lane_branch_as_target(self):
        wt = self.lane("alias")
        self.save(wt, "a.txt", "work")
        row, = worktrees.gc(self.cache, [self.pinned_job(wt)], target=f"lanes/{wt.name}~0", unmerged=True)
        self.assertEqual(row["action"], "kept")
        self.assertTrue((wt / "a.txt").exists())

    def test_gc_keeps_a_worktree_whose_root_git_became_a_directory(self):
        wt = self.lane("rootgit")
        self.save(wt, "a.txt", "x")
        self.git(self.repo, "merge", "-q", "--no-edit", f"lanes/{wt.name}")
        job = self.pinned_job(wt)
        (wt / ".git").unlink()
        self.git(wt, "init", "-q")  # the worker's own repository in place of the gitfile
        row, = worktrees.gc(self.cache, [job])
        self.assertEqual(row["action"], "kept")
        self.assertTrue((wt / ".git").is_dir())


    def test_merged_ignores_a_tag_named_like_the_lane(self):
        wt = self.lane("tagged")
        self.save(wt, "only-here.txt", "unmerged")
        self.git(self.repo, "tag", f"lanes/{wt.name}", "main")  # same short name, points at main
        self.assertFalse(worktrees.merged(f"lanes/{wt.name}", "main", self.repo))

    def test_gc_keeps_a_lane_checked_out_detached(self):
        wt = self.lane("detached")
        self.save(wt, "a.txt", "x")
        self.git(self.repo, "merge", "-q", "--no-edit", f"lanes/{wt.name}")
        job = self.pinned_job(wt)
        self.git(wt, "checkout", "-q", "--detach")
        row, = worktrees.gc(self.cache, [job])
        self.assertEqual(row["action"], "kept")
        self.assertIn("not on its lane branch", row["error"])


if __name__ == "__main__":
    unittest.main()
