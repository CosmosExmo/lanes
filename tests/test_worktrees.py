import os
import shutil
import stat
import subprocess
import sys
import tempfile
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
        with mock.patch.object(worktrees.compat, "wait", side_effect=subprocess.TimeoutExpired("git", 60)):
            result = worktrees.commit(self.repo, "timed out")
        self.assertEqual(result, {"committed": None, "error": "timeout", "files": 0})
        error = "e" * 300 + "\nremaining diagnostics"
        with mock.patch.object(worktrees, "_git", return_value=subprocess.CompletedProcess([], 1, "", error)):
            result = worktrees.commit(self.repo, "failed")
        self.assertEqual(result, {"committed": None, "error": "e" * 200, "files": 0})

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

    def test_gc_removes_leftovers_with_platform_specific_handler(self):
        original_git = worktrees._git
        for windows in (False, True):
            with self.subTest(windows=windows):
                wt = self.lane(f"leftovers-{windows}")
                file = wt / "readonly"

                def leave_file(repo, *args):
                    result = original_git(repo, *args)
                    if args[:2] == ("worktree", "remove") and result.returncode == 0:
                        wt.mkdir()
                        file.touch()
                        if windows and compat.WINDOWS:
                            file.chmod(stat.S_IREAD)
                    return result

                with mock.patch.object(worktrees, "_git", side_effect=leave_file), \
                        mock.patch.object(worktrees, "shutil", wraps=shutil) as fs, \
                        mock.patch.object(worktrees, "compat", wraps=compat, WINDOWS=windows):
                    rows = worktrees.gc(self.cache, [self.job(wt)], unmerged=True)
                    self.assertEqual(rows[0]["action"], "removed:unmerged")
                    self.assertIsNone(rows[0]["error"])
                    kwargs = {"onerror": worktrees._clear_readonly} if windows else {}
                    fs.rmtree.assert_called_once_with(wt, **kwargs)
                self.assertFalse(wt.exists())


if __name__ == "__main__":
    unittest.main()
