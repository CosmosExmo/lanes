import io
import json
import os
import subprocess
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from textwrap import dedent
from unittest import mock

from test_runner import AGY, CODEX, P, RunnerCase, _platform

import lanes
from lanelib import pick, runner, state


SANDBOX_REFUSAL = (
    "2026-12-20T12:00:00Z ERROR codex_core::tools::router: error=exec_command failed: "
    r'CreateProcess { message: "Rejected(\"approval request failed\")" }'
)


class WiringTests(RunnerCase):
    def stub(self, name, source):
        bin_dir = self.tmp / "bin"
        source = dedent(source).lstrip()
        _platform.make_stub(bin_dir, name, "#!/usr/bin/env python3\n" + source, source)
        os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def job_file(self, jid, name):
        return state.CACHE_DIR() / "jobs" / jid / name

    def repo_with_identity(self):
        repo = self.repo()
        self.git_out(repo, "config", "--local", "user.name", "t")
        self.git_out(repo, "config", "--local", "user.email", "t@example.invalid")
        return repo

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            lanes.main(list(args))
        return out.getvalue(), err.getvalue()

    def codex_refusal(self, *, edits):
        self.inv(P("chatgpt", "codex"))
        self.stub("codex", f"""
            import sys
            from pathlib import Path

            if {edits!r}:
                Path("a.txt").write_text("edited")
            print("Finished the available work.")
            print({SANDBOX_REFUSAL!r}, file=sys.stderr)
        """)
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            return self.meta(self.start(CODEX, mode="write", cwd=self.repo(), worktree=True))

    def stub_write_answer(self, answer):
        self.stub("kimi", f"""
            from pathlib import Path

            Path("a.txt").write_text("edited")
            print({answer!r})
        """)

    def test_preamble_warns_write_jobs_against_committing(self):
        sentence = "Leave your changes uncommitted: do not run git commit, git add or git stash"
        self.assertIn(sentence, runner.preamble(write=True))
        self.assertNotIn(sentence, runner.preamble(write=False))

    def test_codex_sandbox_refusal_with_edits_is_done_with_a_note(self):
        meta = self.codex_refusal(edits=True)
        self.assertEqual((meta["status"], meta["rc"]), ("done", 0))
        self.assertEqual((Path(meta["worktree"]) / "a.txt").read_text(), "edited")
        self.assertIn("sandbox refused 1 command", meta["note"])

    def test_codex_sandbox_refusal_without_edits_is_no_changes(self):
        meta = self.codex_refusal(edits=False)
        self.assertEqual((meta["status"], meta["rc"]), ("no_changes", 0))
        self.assertEqual((Path(meta["worktree"]) / "a.txt").read_text(), "a")
        self.assertIn("sandbox refused 1 command", meta["note"])

    def test_codex_unsupported_model_fails_despite_zero_exit(self):
        self.inv(P("chatgpt", "codex"))
        self.stub("codex", """
            import sys

            print("ERROR: The 'x' model is not supported when using Codex with a ChatGPT account.",
                  file=sys.stderr)
        """)
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            meta = self.meta(self.start({**CODEX, "model": "x"}))
        self.assertEqual(meta["rc"], 0)
        self.assertEqual((meta["status"], meta["failure"]), ("failed", "model not found"))

    def test_agy_retries_once_without_effort_and_uses_second_result(self):
        self.inv(P("google:gemini", "agy"))
        log = self.tmp / "agy-argv.jsonl"
        self.stub("agy", """
            import json
            import sys

            from _common import log

            log("agy")
            if "--effort" in sys.argv[1:]:
                print(json.dumps({"error": "The flag --effort is not supported for model gemini-3.8-flash-low"}))
                sys.exit(1)
            print(json.dumps({"response": "Retried answer"}))
        """)
        pythonpath = os.pathsep.join(filter(None, [str(_platform.STUB_SRC), os.environ.get("PYTHONPATH")]))
        os.environ.update(STUB_LOG=str(log), PYTHONPATH=pythonpath)
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            jid = self.start(AGY)
        first, second = [json.loads(line) for line in log.read_text().splitlines()]
        argv = json.loads(self.job_file(jid, "argv.json").read_text())["argv"]
        self.assertIn("--effort", first)
        self.assertNotIn("--effort", argv)
        self.assertEqual(argv, second)
        meta = self.meta(jid)
        self.assertEqual((meta["status"], meta["rc"]), ("done", 0))
        self.assertIs(meta["effort_retried"], True)
        self.assertIn("ran without it", meta["note"])
        self.assertEqual(self.job_file(jid, "out.txt").read_text(), "Retried answer")

    def test_commit_uses_answer_subject_and_records_git_revisions(self):
        repo = self.repo_with_identity()
        base = self.git_out(repo, "rev-parse", "HEAD").strip()
        self.stub_write_answer("\n**Refresh the index**\n\nUpdated the dirty entries.")
        meta = self.meta(self.start(mode="write", cwd=repo, worktree=True, commit=True))
        self.assertEqual(meta["status"], "done")
        wt = meta["worktree"]
        head = self.git_out(wt, "rev-parse", "HEAD").strip()
        self.assertEqual(meta["committed"], head)
        self.assertEqual(self.git_out(wt, "log", "-1", "--format=%s").strip(), "Refresh the index")
        git = meta["git"]
        self.assertEqual((git["base"], git["head"], git["ahead"]), (base, head, 1))

    def test_commit_subject_skips_code_fence_before_first_prose_line(self):
        repo = self.repo_with_identity()
        self.stub_write_answer('```json\n{"checked": true}\n```\n\nRefresh the index')
        meta = self.meta(self.start(mode="write", cwd=repo, worktree=True, commit=True))
        subject = self.git_out(meta["worktree"], "log", "-1", "--format=%s").strip()
        self.assertEqual(subject, "Refresh the index")

    def test_commit_uses_explicit_message(self):
        repo = self.repo_with_identity()
        os.environ["STUB_MODE"] = "write"
        message = "Custom subject\n\nCustom body"
        meta = self.meta(self.start(mode="write", cwd=repo, worktree=True, commit=message))
        self.assertEqual(meta["status"], "done")
        self.assertTrue(meta["committed"])
        self.assertEqual(self.git_out(meta["worktree"], "log", "-1", "--format=%B").rstrip(), message)

    def test_commit_skips_partial_jobs(self):
        repo = self.repo_with_identity()
        base = self.git_out(repo, "rev-parse", "HEAD").strip()
        os.environ["STUB_MODE"] = "writefail"
        meta = self.meta(self.start(mode="write", cwd=repo, worktree=True, commit=True))
        self.assertEqual(meta["status"], "partial")
        self.assertFalse(meta.get("committed"))
        self.assertEqual(self.git_out(meta["worktree"], "rev-parse", "HEAD").strip(), base)

    def test_commit_refuses_read_jobs(self):
        self.assertIn("--commit is for write jobs", self.die(2, mode="read", commit=True))
        self.assertEqual(self.jobs(), [])

    def test_resume_keeps_original_base_and_worktree_id(self):
        repo = self.repo_with_identity()
        os.environ["STUB_MODE"] = "write"
        first = self.start(mode="write", cwd=repo, worktree=True, commit=True)
        original = self.meta(first)
        self.assertTrue(original["committed"])
        self.assertNotEqual(original["committed"], original["base"])

        os.environ["STUB_MODE"] = "write2"
        jid = self.start(mode="write", cwd=repo, resume=first)
        resumed = self.meta(jid)
        self.assertNotEqual(jid, first)
        self.assertEqual(resumed["base"], original["base"])
        self.assertEqual(resumed["lane"], first)
        self.assertEqual(Path(resumed["worktree"]), Path(original["worktree"]))

    def test_timeout_records_reason_and_pid(self):
        self.stub("kimi", "import time\ntime.sleep(3)\n")
        jid = self.start(timeout_s=1)
        meta = self.meta(jid)
        self.assertEqual((meta["status"], meta["rc"]), ("failed", 124))
        self.assertTrue(meta["reason"].startswith("timeout after"), meta["reason"])
        pid = int(self.job_file(jid, "pid").read_text())
        self.assertGreater(pid, 0)
        self.assertIsNone(meta["pgid"])  # cleared once the CLI exited, so pause cannot hit a reused pid

    def test_wait_unpaused_waits_through_pause_and_extends_deadline(self):
        process = mock.Mock(args=["stub"])
        jd = self.tmp / "job"
        with ExitStack() as stack:
            procs = stack.enter_context(mock.patch.object(runner, "procs"))
            clock = stack.enter_context(mock.patch.object(runner, "time"))
            stack.enter_context(mock.patch.object(runner, "POLL", 10))
            wait = stack.enter_context(mock.patch.object(runner.compat, "wait"))
            # The first pause sample is stale at 107. On resume, seven seconds move the deadline to 112.
            clock.monotonic.side_effect = [100, 107, 111]
            procs.paused_seconds.side_effect = [1, 7]
            procs.is_paused.side_effect = [True, False]
            wait.side_effect = [subprocess.TimeoutExpired(process.args, 0.25), 0]
            self.assertEqual(runner._wait_unpaused(process, jd, 5), 0)

        procs.is_paused.assert_any_call(jd)
        self.assertEqual(wait.call_args_list, [mock.call(process, 0.25), mock.call(process, 1)])

    def test_wait_field_reads_saved_json_block_and_reports_missing_field(self):
        response = 'Summary.\n\n```json\n{"a": {"b": "nested value"}}\n```'
        self.stub("kimi", f"print({response!r})\n")
        jid = self.start()
        answer = self.job_file(jid, "answer.json")
        self.assertEqual(json.loads(answer.read_text()), {"a": {"b": "nested value"}})
        self.assertEqual(self.cli("wait", jid, "--field", "a.b"), ("nested value\n", ""))

        _, err = self.cli("wait", jid, "--field", "a.missing")
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("no a.missing in answer.json", err)

    def test_ps_reports_no_running_lanes(self):
        self.assertEqual(self.cli("ps"), ("no running lanes\n", ""))

    def test_gc_dry_run_preserves_merged_worktree_then_gc_marks_only_unmarked_jobs(self):
        repo = self.repo_with_identity()
        os.environ["STUB_MODE"] = "write"
        first = self.start(mode="write", cwd=repo, worktree=True, commit=True)
        os.environ["STUB_MODE"] = "nowrite"
        second = self.start(mode="write", cwd=repo, resume=first)
        runner.mark(second, "reworked")

        meta = self.meta(first)
        self.assertTrue(meta["committed"])
        wt, branch = Path(meta["worktree"]), meta["branch"]
        self.git_out(repo, "merge", "--ff-only", branch)
        listing = self.git_out(repo, "worktree", "list", "--porcelain")
        ledger = state.read_ledger()

        stdout, stderr = self.cli("gc", "--dry-run")
        self.assertIn(f"removed:merged  {branch}", stdout)
        self.assertEqual(stderr, "")
        self.assertTrue((wt / "stub_output.txt").is_file())
        self.assertEqual(self.git_out(wt, "rev-parse", "HEAD").strip(), meta["committed"])
        self.assertEqual(self.git_out(repo, "worktree", "list", "--porcelain"), listing)
        self.assertEqual(state.read_ledger(), ledger)

        stdout, stderr = self.cli("gc")
        self.assertIn(f"removed:merged  {branch}", stdout)
        self.assertIn("ledger rows marked: 1", stdout)
        self.assertEqual(stderr, "")
        self.assertFalse(wt.exists())
        self.assertEqual(self.git_out(repo, "branch", "--list", branch), "")
        self.assertEqual(self.row(first)["outcome"], "used")
        self.assertEqual(self.row(second)["outcome"], "reworked")

    def test_run_uses_config_timeout_when_option_is_omitted(self):
        state.CONFIG_PATH().write_text(json.dumps({"timeouts": {"kimi:review": 41, "kimi": 52, "review": 63}}))
        with mock.patch.object(runner, "start_job", return_value="test-job") as start:
            self.cli("run", "--pool", "kimi", "--cli", "kimi", "--model", "k3", "--effort", "",
                     "--mode", "read", "--kind", "review", "--prompt-file", str(self.prompt()),
                     "--from", "none", "--bg")
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["timeout_s"], 41)

    def test_pick_review_warns_when_no_independent_candidate_is_approved(self):
        self.inv(P("chatgpt", "codex"), P("kimi", "kimi", billing="api", status="api_billing"))
        details = dict(provider=None, effort="low", fits=True, urgency=1.0, brake=False, est_cost={}, reason="")
        same_pool = pick.Candidate(pool="chatgpt", cli="codex", model="gpt-6-luna", needs_approval=False, **details)
        needs_approval = pick.Candidate(pool="kimi", cli="kimi", model="k3", needs_approval=True, **details)
        with mock.patch.object(pick, "rank", return_value=[same_pool, needs_approval]):
            stdout, stderr = self.cli("pick", "--tier", "T1", "--kind", "review", "--author-pool", "chatgpt",
                                      "--from", "none")
        self.assertIn("Review diversity is gone. chatgpt wrote the diff", stderr)
        self.assertNotIn("Review diversity is gone", stdout)

    # ---- findings from the 2.5.0 cross-provider reviews

    def test_answer_quoting_cli_error_patterns_is_not_a_failure(self):
        # a lane that reviews lanes itself quotes adapters.json: rc 0 with an answer is never "model not found"
        self.inv(P("chatgpt", "codex"))
        self.stub("codex", """
            print("adapters.json lists 'model is not supported when using Codex' and"
                  " '--effort is not supported for model'.")
        """)
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            meta = self.meta(self.start(CODEX))
        self.assertEqual(meta["status"], "done")
        self.assertNotIn("effort_retried", meta)

    def test_codex_read_job_refusal_is_only_a_note(self):
        self.inv(P("chatgpt", "codex"))
        self.stub("codex", f"""
            import sys
            print("Here is the full review.")
            print({SANDBOX_REFUSAL!r}, file=sys.stderr)
        """)
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            meta = self.meta(self.start(CODEX))
        self.assertEqual(meta["status"], "done")
        self.assertIn("sandbox refused 1 command", meta["note"])

    def test_commit_failure_makes_the_job_partial(self):
        self.stub_write_answer("Edited a.txt")
        err = {"committed": None, "error": "no git identity (set user.name/user.email)", "files": 1}
        with mock.patch.object(runner.worktrees, "commit", return_value=err):
            meta = self.meta(self.start(mode="write", cwd=self.repo_with_identity(), worktree=True, commit=True))
        self.assertEqual(meta["status"], "partial")
        self.assertIn("commit failed: no git identity", meta["reason"])

    def test_worker_that_rewrites_dot_git_fails_the_job(self):
        self.stub("kimi", """
            from pathlib import Path
            Path("a.txt").write_text("edited")
            Path(".git").unlink()  # Windows marks .git hidden, and a hidden file cannot be opened for "w"
            Path(".git").write_text("gitdir: ./fake")
            print("done")
        """)
        meta = self.meta(self.start(mode="write", cwd=self.repo(), worktree=True))
        self.assertEqual((meta["status"], meta["failure"]), ("failed", "git status failed"))
        self.assertIn("changed or removed the worktree's .git", meta["note"])
        self.assertTrue(meta["gitdir"])

    def test_add_dir_overlapping_the_repo_git_dir_is_refused(self):
        self.inv(P("chatgpt", "codex"))  # codex takes --add-dir in write modes (kimi ignores it)
        repo = self.repo()
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            err = self.die(2, lane=CODEX, mode="write", cwd=repo, worktree=True, add_dirs=[str(repo)])
            self.assertIn("worker-writable", err)  # the admin dir itself would be writable
            err = self.die(2, lane=CODEX, mode="write", cwd=repo, worktree=True,
                           add_dirs=[str(repo / ".git" / "objects")])
        self.assertIn("overlaps the repo's git dir", err)
        self.assertEqual(list((state.CACHE_DIR() / "jobs").glob("*")), [])  # rolled back

    def test_error_json_without_answer_field_still_counts_as_cli_error(self):
        self.inv(P("google:gemini", "agy"))
        self.stub("agy", """
            import json
            print(json.dumps({"status": "ERROR", "error": "model x is not recognized as a known model"}))
        """)
        with mock.patch.object(runner.discover, "read_pool_windows", return_value=None):
            meta = self.meta(self.start(AGY))
        self.assertEqual((meta["status"], meta["failure"]), ("failed", "model not found"))
