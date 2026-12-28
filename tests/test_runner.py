import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from lanelib import discover, quota, runner, state
from lanelib.discover import Pool

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import _platform  # noqa: E402

STUBS = _platform.stubs_dir()
ADAPTERS = json.loads((ROOT / "adapters.json").read_text())
NOW = time.time()
KIMI = {"pool": "kimi", "cli": "kimi", "provider": None, "model": "k3", "effort": ""}
CODEX = {"pool": "chatgpt", "cli": "codex", "provider": None, "model": "gpt-6-luna", "effort": "low"}
AGY = {"pool": "google:gemini", "cli": "agy", "provider": None, "model": "gemini-3.8-flash-low", "effort": "low"}
META = {"tier": "T0", "kind": "read", "task": "unit test"}


def P(pid, cli, billing="subscription", status="usable", windows=(), until=0.0, provider=None, overage=False,
      access=None):
    acc = [{"cli": cli, "provider": provider, "models": []}] if access is None else access
    return Pool(pid, cli, status, billing, overage, list(windows), ["m"], "", NOW, acc, until)


class RunnerCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = {**_platform.home_env(self.tmp / "home"), "LANES_CACHE": str(self.tmp / "cache"),
               "LANES_CONFIG": str(self.tmp / "cfg.json"), "STUB_MODE": "nowrite",
               "PATH": f"{STUBS}{os.pathsep}{os.environ['PATH']}"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("LANES_DEPTH", None)
        poll = mock.patch.object(runner, "POLL", 0.05)
        poll.start()
        self.addCleanup(poll.stop)
        self.inv(P("kimi", "kimi"))

    def inv(self, *pools):
        state.write_inventory({"version": 1, "pools": {p.id: p.to_dict() for p in pools}})

    def prompt(self, text="do the thing"):
        p = self.tmp / "prompt.in"
        p.write_text(text)
        return p

    def repo(self):
        d = self.tmp / "repo"
        d.mkdir()
        git = lambda *a: subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                         *a], check=True, capture_output=True)
        git("init", "-q")
        (d / "a.txt").write_text("a")
        git("add", ".")
        git("commit", "-qm", "init")
        return d

    def start(self, lane=KIMI, mode="read", cwd=None, **kw):
        a = dict(cwd=cwd or self.tmp, worktree=False, resume=None, bg=False, allow_spend=False,
                 timeout_s=60, meta=META)
        a.update(kw)
        return runner.start_job(lane, mode, self.prompt(), **a)

    def die(self, code, **kw):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as cm:
                self.start(**kw)
        self.assertEqual(cm.exception.code, code)
        return err.getvalue()

    def jobs(self):
        d = state.CACHE_DIR() / "jobs"
        return os.listdir(d) if d.is_dir() else []

    def meta(self, jid):
        return json.loads((state.CACHE_DIR() / "jobs" / jid / "meta.json").read_text())

    def row(self, jid):
        return next(r for r in state.read_ledger() if r["job"] == jid)

    def git_out(self, d, *a):
        return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout


class EnvArgvTests(RunnerCase):
    def test_child_env_strips_api_keys(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "y", "KIMI_API_KEY": "z"}):
            for cli in ("codex", "claude", "kimi"):
                env = runner.child_env(ADAPTERS[cli], "read")
                self.assertFalse({"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "KIMI_API_KEY"} & set(env))
                self.assertEqual(env["LANES_DEPTH"], "1")

    def test_router_argv_is_fully_qualified_and_guarded(self):
        pf, out = self.prompt(), self.tmp / "out"
        pi = {"pool": "chatgpt", "cli": "pi", "provider": "openai-codex", "model": "gpt-6-luna", "effort": "low"}
        argv, stdin = runner.build_argv(ADAPTERS["pi"], pi, "read", pf, out, 60)
        self.assertIn("openai-codex/gpt-6-luna:low", argv)
        self.assertIn("--no-extensions", argv)
        self.assertEqual(stdin, os.devnull)
        self.assertEqual(runner.child_env(ADAPTERS["pi"], "read")["PI_SUBAGENT_MAX_DEPTH"], "0")
        oc = {"pool": "chatgpt", "cli": "opencode", "provider": "openai", "model": "gpt-6-luna", "effort": "low"}
        for mode in ("read", "write"):
            argv, _ = runner.build_argv(ADAPTERS["opencode"], oc, mode, pf, out, 60)
            self.assertIn("--standalone", argv)
            self.assertIn("openai/gpt-6-luna#low", argv)
            cfg = json.loads(runner.child_env(ADAPTERS["opencode"], mode)["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(cfg["permission"]["subagent"], "deny")

    def test_agy_effort_dropped_only_for_listed_models_and_default(self):
        pf = self.prompt()
        for model, effort, has in (("gemini-3.8-flash-low", "low", True), ("claude-sonnet-5-5", "high", True),
                                   ("gemini-pro-orchestrator-argon", "high", False),
                                   ("gemini-3.8-flash-low", "default", False)):
            lane = {**AGY, "model": model, "effort": effort}
            for mode in ("read", "write", "write_shell"):
                argv, _ = runner.build_argv(ADAPTERS["agy"], lane, mode, pf, self.tmp / "o", 60)
                self.assertEqual("--effort" in argv, has, (model, effort, mode))
                self.assertEqual(effort in argv, has, (model, effort, mode))  # the value goes with the flag
                self.assertEqual(argv[argv.index("--model") + 1], model)

    def test_probe_template_drops_effort_for_orchestrator_models(self):
        tpl = ADAPTERS["agy"]["run"]["read"]
        for model, kept in (("gemini-pro-orchestrator-argon", False), ("gemini-pro-orchestrator-neon", False),
                            ("gemini-4-neon-low", True)):
            argv = discover.fill_template(discover.without_effort(ADAPTERS["agy"], model, "low", tpl),
                                          model=model, effort="low", prompt="p", cwd="c")
            self.assertEqual("--effort" in argv, kept, model)

    def test_effort_drop_survives_a_prompt_that_looks_like_the_flag(self):
        pf = self.prompt("--effort")
        lane = {**AGY, "model": "gemini-pro-orchestrator-argon", "effort": "high"}
        argv, _ = runner.build_argv(ADAPTERS["agy"], lane, "read", pf, self.tmp / "o", 60)
        self.assertEqual(argv.count("--effort"), 1)  # only the prompt text itself
        self.assertNotIn("high", argv)

    def test_claude_argv_is_guarded_and_reads_prompt_on_stdin(self):
        pf = self.prompt("PROMPT-BODY")
        lane = {"pool": "anthropic", "cli": "claude", "provider": None, "model": "sonnet", "effort": "low"}
        for mode in ("read", "write", "write_shell"):
            argv, stdin = runner.build_argv(ADAPTERS["claude"], lane, mode, pf, self.tmp / "o", 60)
            self.assertEqual(argv[-2:], ["--disallowedTools", "Agent"])
            self.assertEqual(stdin, str(pf))
            self.assertNotIn("PROMPT-BODY", " ".join(argv))

    def test_placeholders_filled_including_prompt_text_and_timeout(self):
        pf = self.prompt("PROMPT-BODY")
        lane = {"pool": "qwen", "cli": "qwen", "provider": None, "model": "q1", "effort": ""}
        argv, _ = runner.build_argv(ADAPTERS["qwen"], lane, "read", pf, self.tmp / "o", 77)
        self.assertIn("77", argv)
        self.assertIn("PROMPT-BODY", argv)
        self.assertFalse([a for a in argv if "{" in a])


class RefusalTests(RunnerCase):
    def test_run_refuses_when_nested(self):
        with mock.patch.dict(os.environ, {"LANES_DEPTH": "1"}):
            self.assertIn("nested delegation refused", self.die(3))

    def test_api_lane_needs_allow_spend(self):
        self.inv(P("api:deepseek", "opencode", billing="api", status="api_billing", provider="deepseek"))
        lane = {"pool": "api:deepseek", "cli": "opencode", "provider": "deepseek", "model": "m", "effort": "low"}
        self.assertIn("approval needed: api:deepseek is api-billed", self.die(4, lane=lane))
        jid = self.start(lane, allow_spend=True)
        self.assertEqual(self.meta(jid)["status"], "done")

    def test_unavailable_and_unknown_pools(self):
        self.inv(P("kimi", "kimi", status="not_logged_in"))
        self.assertIn("kimi unavailable: not_logged_in", self.die(2))
        self.inv(P("kimi", "kimi", status="exhausted", until=NOW + 3600))
        self.assertIn("kimi unavailable: exhausted", self.die(2))
        self.inv(P("kimi", "kimi", status="exhausted", until=NOW - 5))  # reset has passed
        self.assertEqual(self.meta(self.start())["status"], "done")
        self.inv()
        self.assertIn("run lanes discover first", self.die(2))

    def test_lane_must_be_in_the_pools_discovered_access(self):
        """C1: the spend gate is bound to the lane that runs, not to the pool name the caller claims."""
        self.inv(P("chatgpt", "codex", access=[{"cli": "codex", "provider": None, "models": ["gpt-6-luna-low"]},
                                               {"cli": "pi", "provider": "openai-codex", "models": ["gpt-6-luna"]}]))
        pi_api = {"pool": "chatgpt", "cli": "pi", "provider": "openai", "model": "gpt-6-luna", "effort": "low"}
        self.assertIn("lane not in discovered access for chatgpt", self.die(2, lane=pi_api))
        wrong_cli = {**CODEX, "cli": "opencode"}
        self.assertIn("lane not in discovered access for chatgpt", self.die(2, lane=wrong_cli))
        wrong_model = {**CODEX, "model": "gpt-9-sol"}
        self.assertIn("lane not in discovered access for chatgpt", self.die(2, lane=wrong_model))
        self.assertEqual(self.jobs(), [])  # nothing spawned or prepared
        with mock.patch.object(discover, "read_pool_windows", return_value=None):
            for lane in (CODEX, {**CODEX, "model": "gpt-6-luna-low"},  # effort suffix is not part of the base
                         {**pi_api, "provider": "openai-codex"}):
                self.assertEqual(self.meta(self.start(lane))["status"], "done")

    def test_write_job_needs_git_repo(self):
        self.assertIn("write jobs need a git repo", self.die(2, mode="write", worktree=True))

    def test_bad_job_ids_are_rejected(self):
        with mock.patch("sys.stderr", io.StringIO()):
            for f in (lambda: runner.wait_jobs(["../x"], 1), lambda: runner.mark("a/b", "ok"),
                      lambda: runner.exec_job("..")):
                with self.assertRaises(SystemExit):
                    f()


class PlanLimitTests(RunnerCase):
    """C3: the runner re-checks the plan limit of overage-capable pools, it does not trust pick."""

    def setUp(self):
        super().setUp()
        self.inv(P("chatgpt", "codex", overage=True))

    def windows(self, used5h, usedw=10.0):
        return [quota.Window("5h", used5h, NOW + 3600, 300), quota.Window("weekly", usedw, NOW + 86400, 10080)]

    def run_with(self, ws, **kw):
        with mock.patch.object(discover, "read_pool_windows", return_value=ws) as m:
            return m, self.start(CODEX, **kw)

    def test_job_that_would_cross_the_plan_limit_is_refused(self):
        with mock.patch.object(discover, "read_pool_windows", return_value=self.windows(99.0)):
            err = self.die(4, lane=CODEX)
        self.assertIn("would cross the plan limit of chatgpt", err)
        self.assertEqual(self.jobs(), [])

    def test_allow_spend_overrides_the_plan_limit(self):
        self.assertEqual(self.meta(self.run_with(self.windows(99.0), allow_spend=True)[1])["status"], "done")

    def test_job_that_fits_runs_and_records_est_cost(self):
        _, jid = self.run_with(self.windows(10.0))
        m = self.meta(jid)
        self.assertEqual(m["status"], "done")
        self.assertEqual(set(m["est_cost"]), {"5h", "weekly"})

    def test_unreadable_quota_fails_closed(self):
        with mock.patch.object(discover, "read_pool_windows", return_value=None):
            self.assertIn("would cross the plan limit of chatgpt", self.die(4, lane=CODEX))

    def test_running_jobs_est_cost_is_subtracted(self):
        other = state.CACHE_DIR() / "jobs" / "20200101-000000-aaaa"
        other.mkdir(parents=True)
        (other / "meta.json").write_text(json.dumps({"job": "x", "pool": "chatgpt", "status": "running",
                                                      "started": NOW - 5, "pid": os.getpid(),
                                                      "est_cost": {"5h": 14.0, "weekly": 1.0}}))
        with mock.patch.object(discover, "read_pool_windows", return_value=self.windows(85.0)):
            self.assertIn("would cross the plan limit", self.die(4, lane=CODEX))  # 15 left - 14 busy < 3
        (other / "meta.json").write_text(json.dumps({"job": "x", "pool": "chatgpt", "status": "done",
                                                      "started": NOW - 500, "finished": NOW - 400,
                                                      "est_cost": {"5h": 14.0}}))
        with mock.patch.object(discover, "read_pool_windows", return_value=self.windows(85.0)):
            self.assertEqual(self.meta(self.start(CODEX))["status"], "done")  # 15 left >= 3

    def test_two_simultaneous_starts_with_room_for_one_do_not_both_pass(self):
        """C3 race: fit check and est_cost reservation are one atomic step under reserve.lock."""
        slow = self.tmp / "bin"
        _platform.make_stub(slow, "codex", "#!/bin/sh\nsleep 2\n", "import time; time.sleep(2)")  # job 1 stays running
        os.environ["PATH"] = f"{slow}{os.pathsep}{os.environ['PATH']}"
        real_busy, barrier, results = runner._busy_cost, threading.Barrier(2), []

        def gap(*a, **k):  # widen the window between "read busy jobs" and "write my meta"
            busy = real_busy(*a, **k)
            time.sleep(0.4)
            return busy

        def go():
            barrier.wait()
            try:
                results.append(("started", self.start(CODEX)))
            except SystemExit as e:
                results.append(("exit", e.code))

        # 5h: 4% left; a T0 job costs 3% -> exactly one fits, the second sees 4 - 3 < 3
        with mock.patch.object(discover, "read_pool_windows", return_value=self.windows(96.0)), \
                mock.patch.object(runner, "_busy_cost", gap), mock.patch("sys.stderr", io.StringIO()):
            ts = [threading.Thread(target=go) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(sorted(r[0] for r in results), ["exit", "started"], results)
        self.assertEqual([r[1] for r in results if r[0] == "exit"], [4])
        self.assertEqual(len(self.jobs()), 1)

    def test_non_overage_pools_are_not_checked(self):
        self.inv(P("chatgpt", "codex"))
        with mock.patch.object(discover, "read_pool_windows", return_value=None):  # would fail closed if checked
            self.assertEqual(self.meta(self.start(CODEX))["status"], "done")


class WorktreeTests(RunnerCase):
    def test_write_modes_need_a_worktree(self):
        """C4: write jobs never run in the caller's checkout."""
        repo = self.repo()
        for mode in ("write", "write_shell"):
            self.assertIn("write jobs need --worktree", self.die(2, mode=mode, cwd=repo))
        self.assertEqual(self.jobs(), [])

    def test_write_job_in_worktree_creates_branch(self):
        os.environ["STUB_MODE"] = "write"
        repo = self.repo()
        jid = self.start(mode="write", cwd=repo, worktree=True)
        wt = state.CACHE_DIR() / "worktrees" / jid
        self.assertEqual((wt / "stub_output.txt").read_text(), "changed")
        self.assertFalse((repo / "stub_output.txt").exists())
        self.assertIn(f"lanes/{jid}", self.git_out(repo, "branch", "--list"))
        m = self.meta(jid)
        self.assertEqual((m["status"], m["worktree"]), ("done", str(wt)))
        self.assertEqual(self.row(jid)["worktree"], f"worktrees/{jid}")  # I4: relative to the cache, no home path

    def test_child_pwd_follows_the_worktree(self):
        """Real opencode wrote into the launching checkout because $PWD still named it."""
        wt = self.tmp / "wt"
        wt.mkdir()
        jd = runner._jobs() / "j1"
        jd.mkdir(parents=True)
        spec = {"argv": [sys.executable, "-c", "import os;print(os.environ['PWD'], os.getcwd())"], "stdin": os.devnull}
        with mock.patch.dict(os.environ, {"PWD": str(self.tmp)}):
            runner._spawn(spec, {"job": "j1", "cwd": str(wt)}, dict(os.environ), 30)
        self.assertEqual((jd / "stdout.txt").read_text().split(), [str(wt), str(wt.resolve())])

    def test_changes_with_a_nonzero_exit_are_partial_and_kept(self):
        """I2: edits plus a failing exit code is neither done nor failed: the worktree is kept for review."""
        os.environ["STUB_MODE"] = "writefail"
        repo = self.repo()
        jid = self.start(mode="write", cwd=repo, worktree=True)
        wt = state.CACHE_DIR() / "worktrees" / jid
        self.assertEqual((self.meta(jid)["status"], self.meta(jid)["rc"]), ("partial", 1))
        self.assertEqual(self.row(jid)["status"], "partial")
        self.assertEqual((wt / "stub_output.txt").read_text(), "partial")
        os.environ["STUB_MODE"] = "broken"  # no edits and a failing exit stays failed
        self.assertEqual(self.meta(self.start(mode="write", cwd=repo, worktree=True))["status"], "failed")

    def test_git_failure_after_the_run_is_failed_not_no_changes(self):
        """M3"""
        os.environ["STUB_MODE"] = "breakgit,nowrite"
        jid = self.start(mode="write", cwd=self.repo(), worktree=True)
        m = self.meta(jid)
        self.assertEqual((m["status"], m["failure"]), ("failed", "git status failed"))
        self.assertEqual(self.row(jid)["status"], "failed")

    def test_preparation_failure_rolls_back_worktree_branch_and_job_dir(self):
        """M3"""
        repo = self.repo()
        for patch in (mock.patch.object(runner, "_snapshot", side_effect=RuntimeError("git status failed")),
                      mock.patch.object(runner, "build_argv", side_effect=SystemExit(2))):
            with patch, mock.patch("sys.stderr", io.StringIO()):
                with self.assertRaises((SystemExit, RuntimeError)):
                    self.start(mode="write", cwd=repo, worktree=True)
            self.assertEqual(self.jobs(), [])
            wts = state.CACHE_DIR() / "worktrees"
            self.assertEqual(os.listdir(wts) if wts.is_dir() else [], [])
            self.assertNotIn("lanes/", self.git_out(repo, "branch", "--list"))
            self.assertNotIn("lanes/", self.git_out(repo, "worktree", "list"))

    def test_write_job_without_diff_is_no_changes(self):
        os.environ["STUB_MODE"] = "nowrite"
        jid = self.start(mode="write", cwd=self.repo(), worktree=True)
        self.assertEqual(self.meta(jid)["status"], "no_changes")
        self.assertEqual(self.row(jid)["status"], "no_changes")

    def test_resume_reuses_worktree(self):
        os.environ["STUB_MODE"] = "write"
        repo = self.repo()
        first = self.start(mode="write", cwd=repo, worktree=True)
        os.environ["STUB_MODE"] = "nowrite"
        second = self.start(mode="write", cwd=repo, worktree=True, resume=first)
        self.assertNotEqual(first, second)
        self.assertEqual(self.meta(second)["worktree"], self.meta(first)["worktree"])
        self.assertEqual(self.meta(second)["status"], "no_changes")  # earlier edits are not new changes
        self.assertEqual(len(list((state.CACHE_DIR() / "worktrees").iterdir())), 1)

    def test_resume_editing_an_untracked_file_is_not_no_changes(self):
        os.environ["STUB_MODE"] = "write"
        repo = self.repo()
        first = self.start(mode="write", cwd=repo, worktree=True)
        os.environ["STUB_MODE"] = "write2"  # rewrites the file job 1 created (still untracked)
        second = self.start(mode="write", cwd=repo, worktree=True, resume=first)
        wt = state.CACHE_DIR() / "worktrees" / first
        self.assertEqual((wt / "stub_output.txt").read_text(), "changed again")
        self.assertEqual(self.meta(second)["status"], "done")

    def test_resume_of_unknown_worktree_fails(self):
        self.assertIn("unknown worktree", self.die(2, mode="write", worktree=True, resume="nope"))


class ExecTests(RunnerCase):
    def test_limit_error_marks_pool_exhausted(self):
        os.environ["STUB_MODE"] = "limit"
        soon = NOW + 1800
        self.inv(P("chatgpt", "codex", windows=[quota.Window("weekly", 10, NOW + 86400, 10080),
                                                quota.Window("5h", 10, soon, 300)]))
        with mock.patch.object(discover, "read_pool_windows", return_value=None):
            jid = self.start(CODEX)
        self.assertEqual(self.meta(jid)["status"], "limit")
        p = state.read_inventory(None)["pools"]["chatgpt"]
        self.assertEqual((p["status"], p["exhausted_until"]), ("exhausted", soon))
        self.assertIn("chatgpt unavailable", self.die(2, lane=CODEX))

    def test_limit_without_windows_blocks_for_an_hour(self):
        os.environ["STUB_MODE"] = "limit"
        self.start()
        p = state.read_inventory(None)["pools"]["kimi"]
        self.assertAlmostEqual(p["exhausted_until"], time.time() + 3600, delta=30)

    def test_other_failures_are_failed_not_limit(self):
        os.environ["STUB_MODE"] = "broken"  # model_call: "something broke", exit 1
        jid = self.start()
        self.assertEqual((self.meta(jid)["status"], self.meta(jid)["rc"]), ("failed", 1))
        self.assertEqual(state.read_inventory(None)["pools"]["kimi"]["status"], "usable")

    def test_classify_failure(self):
        a = ADAPTERS["codex"]
        self.assertIsNone(runner.classify_failure(a, 0, "usage_limit_exceeded in the answer", ""))
        self.assertEqual(runner.classify_failure(a, 1, "", "Error: Usage_Limit_Exceeded"), "limit")
        self.assertEqual(runner.classify_failure(a, 1, "", "401 Unauthorized"), "auth")
        self.assertEqual(runner.classify_failure(a, 124, "", "timeout"), "error")

    def test_bg_then_wait_returns_done(self):
        jid = self.start(bg=True)
        res = runner.wait_jobs([jid], 60)
        self.assertEqual([(r["job"], r["status"]) for r in res], [(jid, "done")])
        self.assertEqual(self.row(jid)["status"], "done")

    def test_wait_times_out_and_reaps_dead_jobs(self):
        jid = self.start()
        m = self.meta(jid)
        m.update(status="running", pid=2 ** 22 + 12345)  # no such process
        (state.CACHE_DIR() / "jobs" / jid / "meta.json").write_text(json.dumps(m))
        self.assertEqual(runner.wait_jobs([jid], 5)[0]["status"], "failed")
        m.update(status="running", pid=os.getpid())  # alive and never finishing
        (state.CACHE_DIR() / "jobs" / jid / "meta.json").write_text(json.dumps(m))
        t = time.time()
        self.assertEqual(runner.wait_jobs([jid], 0.2)[0]["status"], "running")
        self.assertLess(time.time() - t, 3)
        self.assertEqual(runner.wait_jobs(["20200101-000000-dead"], 1)[0]["status"], "unknown")

    @unittest.skipIf(_platform.WINDOWS, "POSIX process groups; Windows: test_compat.test_agent_dies_with_killed_wrapper")
    def test_dead_wrapper_takes_its_agent_process_group_with_it(self):
        """I3: a wrapper that dies leaves the agent (own session) running; reaping must kill that group."""
        slow = self.tmp / "bin"
        slow.mkdir()
        (slow / "kimi").write_text("#!/bin/sh\ntrap '' TERM HUP\nsleep 60\n")
        (slow / "kimi").chmod(0o755)
        os.environ["PATH"] = f"{slow}{os.pathsep}{os.environ['PATH']}"
        jid = self.start(bg=True, timeout_s=120)
        for _ in range(100):
            m = self.meta(jid)
            if m.get("pgid") and m.get("pid"):
                break
            time.sleep(0.1)
        self.assertTrue(m.get("pgid"), "meta carries the agent's process group id")
        os.kill(m["pid"], signal.SIGKILL)
        os.waitpid(m["pid"], 0)  # the wrapper was our child: no zombie that still answers kill(pid, 0)
        os.killpg(m["pgid"], 0)  # the agent group outlives its wrapper
        self.assertEqual(runner.wait_jobs([jid], 5)[0]["status"], "failed")
        for _ in range(50):
            try:
                os.killpg(m["pgid"], 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("agent process group survived the reap")

    def test_timeout_kills_the_job(self):
        slow = self.tmp / "bin"
        _platform.make_stub(slow, "kimi", "#!/bin/sh\nsleep 30\n", "import time; time.sleep(30)")
        os.environ["PATH"] = f"{slow}{os.pathsep}{os.environ['PATH']}"
        t = time.time()
        jid = self.start(timeout_s=1)
        self.assertLess(time.time() - t, 15)
        self.assertEqual((self.meta(jid)["status"], self.meta(jid)["rc"]), ("failed", 124))

    @unittest.skipIf(_platform.WINDOWS, "sends POSIX signals to the test process itself")
    def test_interrupt_kills_the_foreground_child(self):
        slow = self.tmp / "bin"
        slow.mkdir()
        pidfile = self.tmp / "child.pid"
        (slow / "kimi").write_text(f"#!/bin/sh\necho $$ > {pidfile}\nsleep 30\n")
        (slow / "kimi").chmod(0o755)
        os.environ["PATH"] = f"{slow}{os.pathsep}{os.environ['PATH']}"
        for sig in (signal.SIGINT, signal.SIGTERM):
            pidfile.unlink(missing_ok=True)
            timer = threading.Timer(1.5, os.kill, (os.getpid(), sig))
            timer.start()
            self.addCleanup(timer.cancel)
            with self.assertRaises(KeyboardInterrupt):
                self.start()
            pgid = int(pidfile.read_text())
            for _ in range(50):  # group gone (reaped) within a moment
                try:
                    os.killpg(pgid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                self.fail(f"child group survived {sig.name}")
            last = max((state.CACHE_DIR() / "jobs").iterdir(), key=lambda d: d.stat().st_mtime_ns)
            self.assertEqual(json.loads((last / "meta.json").read_text())["status"], "failed")

    def test_answer_extraction(self):
        os.environ["STUB_MODE"] = "json"
        out = lambda j: (state.CACHE_DIR() / "jobs" / j / "out.txt").read_text()
        claude = {"pool": "anthropic", "cli": "claude", "provider": None, "model": "sonnet", "effort": "low"}
        self.inv(P("anthropic", "claude"), P("chatgpt", "codex"), P("kimi", "kimi"))
        with mock.patch.object(discover, "read_pool_windows", return_value=None):
            self.assertEqual(out(self.start(claude)), "ANSWER")  # answer_field "result"
            self.assertEqual(out(self.start(CODEX)), "ANSWER")  # {out} file written by the CLI
            self.assertIn('"result"', out(self.start()))  # no answer_field: raw stdout
        jid = self.start()
        d = state.CACHE_DIR() / "jobs" / jid
        for n in ("prompt.txt", "argv.json", "meta.json", "stdout.txt", "stderr.txt", "out.txt"):
            if not _platform.WINDOWS:  # no POSIX modes on Windows
                self.assertEqual((d / n).stat().st_mode & 0o777, 0o600, n)
        self.assertTrue((d / "prompt.txt").read_text().startswith(runner.PREAMBLE))
        self.assertIn("do the thing", (d / "prompt.txt").read_text())


class AddDirTests(RunnerCase):
    def argv(self, jid):
        return json.loads((runner._jobs() / jid / "argv.json").read_text())["argv"]

    def pairs(self, argv):
        return [argv[i + 1] for i, a in enumerate(argv) if a == "--add-dir"]

    def test_codex_write_gets_add_dir_but_read_does_not(self):
        pf, extra = self.prompt(), [str(self.tmp / "tgt")]
        argv, _ = runner.build_argv(ADAPTERS["codex"], CODEX, "write", pf, self.tmp / "o", 60, add_dirs=extra)
        self.assertEqual(self.pairs(argv), extra)
        argv, _ = runner.build_argv(ADAPTERS["codex"], CODEX, "read", pf, self.tmp / "o", 60, add_dirs=extra)
        self.assertEqual(self.pairs(argv), [])  # read-only sandbox: nothing is writable

    def test_agy_gets_add_dir_in_read_mode_only(self):
        pf, extra = self.prompt(), [str(self.tmp / "notes")]
        argv, _ = runner.build_argv(ADAPTERS["agy"], AGY, "read", pf, self.tmp / "o", 60, add_dirs=extra)
        self.assertEqual(self.pairs(argv), extra)
        for mode in ("write", "write_shell"):  # agy makes an added dir an editable workspace extension
            argv, _ = runner.build_argv(ADAPTERS["agy"], AGY, mode, pf, self.tmp / "o", 60, add_dirs=extra)
            self.assertEqual(self.pairs(argv), [], mode)

    def test_clis_without_the_flag_get_nothing(self):
        pf = self.prompt()
        argv, _ = runner.build_argv(ADAPTERS["kimi"], KIMI, "read", pf, self.tmp / "o", 60, add_dirs=["x"])
        self.assertNotIn("--add-dir", argv)

    def test_codex_worktree_job_gets_only_the_dirs_asked_for(self):
        self.inv(P("chatgpt", "codex"))
        repo, target = self.repo(), self.tmp / "target"
        target.mkdir()
        jid = self.start(CODEX, mode="write", cwd=repo, worktree=True, add_dirs=[str(target)])
        dirs = self.pairs(self.argv(jid))
        self.assertEqual([Path(d) for d in dirs], [target.resolve()])  # no git metadata is ever granted
        self.assertEqual(self.meta(jid)["add_dirs"], dirs)
        prompt = (runner._jobs() / jid / "prompt.txt").read_text()
        self.assertIn(f"these directories: {target.resolve()}.", prompt)

    def test_worktree_job_without_add_dir_has_no_flag_and_plain_preamble(self):
        self.inv(P("chatgpt", "codex"))
        jid = self.start(CODEX, mode="write", cwd=self.repo(), worktree=True)
        self.assertEqual(self.pairs(self.argv(jid)), [])
        self.assertEqual(self.meta(jid)["add_dirs"], [])
        self.assertIn("Write only inside the current directory.", (runner._jobs() / jid / "prompt.txt").read_text())

    def test_ignored_add_dir_is_not_recorded_or_announced(self):
        self.inv(P("google:gemini", "agy"))
        d = self.tmp / "d"
        d.mkdir()
        with mock.patch("sys.stderr", io.StringIO()) as err:
            jid = self.start(AGY, mode="write", cwd=self.repo(), worktree=True, add_dirs=[str(d)])
        self.assertIn("does not take --add-dir in write mode", err.getvalue())
        self.assertEqual(self.meta(jid)["add_dirs"], [])
        self.assertNotIn(str(d), (runner._jobs() / jid / "prompt.txt").read_text())

    def test_read_job_without_add_dir_has_no_flag(self):
        self.inv(P("chatgpt", "codex"))
        self.assertEqual(self.pairs(self.argv(self.start(CODEX))), [])

    def test_empty_or_missing_add_dir_is_refused(self):
        for bad in ("", "   "):
            self.assertIn("got an empty value", self.die(2, add_dirs=[bad]))
        self.assertIn("--add-dir is not a directory", self.die(2, add_dirs=[str(self.tmp / "nope")]))

    def test_relative_add_dir_is_relative_to_the_job_cwd(self):
        self.inv(P("chatgpt", "codex"))
        repo = self.repo()
        (repo / "sub").mkdir()
        jid = self.start(CODEX, mode="write", cwd=repo, worktree=True, add_dirs=["sub", "./sub"])
        self.assertEqual([Path(d) for d in self.meta(jid)["add_dirs"]], [(repo / "sub").resolve()])  # once

    def test_outside_paths_windows_style(self):
        text = (r'read E:\notes\a.md and "C:\Users\Jane Doe\x y.md", C:/Users/x/s.log, https://h/p/q?f=/a/b, '
                r'E:\dev\my wt\in.rs. and E:\dev\wt\..\sec\k.pem, \\srv\sh\f.txt, /plan, </div>, E:\notes\a.md.')
        self.assertEqual(runner.outside_paths(text, [r"E:\dev\my wt"]),
                         [r"C:\Users\Jane Doe\x y.md", r"E:\notes\a.md", "C:/Users/x/s.log",
                          r"E:\dev\wt\..\sec\k.pem", r"\\srv\sh\f.txt"])

    def test_outside_paths_posix_and_roots(self):
        text = "see /home/u/n.txt, /tmp/w/../x/y.rs and /work/wt/in.rs and /work/wt/../o.rs"
        self.assertEqual(runner.outside_paths(text, ["/work/wt", "/tmp/x"]), ["/home/u/n.txt", "/work/wt/../o.rs"])
        self.assertEqual(runner.outside_paths("E:\\b\\f.md", [r"E:\a", r"E:\b"]), [])  # extra roots count

    @unittest.skipIf(_platform.WINDOWS, "symlinks need a privilege on Windows")
    def test_outside_paths_through_a_symlink(self):
        base = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        (base / "real").mkdir()
        (base / "link").symlink_to(base / "real")
        text = f"read {base}/link/a.md and {base}/other/b.md"
        self.assertEqual(runner.outside_paths(text, [str(base / "real")]), [f"{base}/other/b.md"])

    def test_agy_warning_goes_away_when_the_dir_is_granted(self):
        self.inv(P("google:gemini", "agy"))
        notes = Path(tempfile.mkdtemp())  # outside self.tmp (and so outside the cwd and the cache)
        self.addCleanup(shutil.rmtree, notes, True)
        (notes / "a.md").write_text("x")
        pf = self.tmp / "p.in"
        pf.write_text(f'read "{notes / "a.md"}"')
        for extra, warned in (([], True), ([str(notes)], False)):
            with mock.patch("sys.stderr", io.StringIO()) as err:
                runner.start_job(AGY, "read", pf, cwd=self.tmp, worktree=False, resume=None, bg=False,
                                 allow_spend=False, timeout_s=60, meta=META, add_dirs=extra)
            self.assertEqual("agy reads only its working directory" in err.getvalue(), warned)

    def test_add_dir_of_the_lanes_cache_or_install_is_refused(self):
        self.inv(P("chatgpt", "codex"))
        cache = state.CACHE_DIR()
        (cache / "worktrees").mkdir(parents=True, exist_ok=True)
        for bad in (cache, cache / "worktrees", cache.parent, runner.ROOT, runner.ROOT / "scripts", runner.ROOT.parent):
            msg = self.die(2, lane=CODEX, add_dirs=[str(bad)])
            # the cache is checked first, so a dir that holds both (the install's parent when the checkout and the
            # test's temp dir share /tmp) names the cache
            c, b = cache.resolve(), Path(bad).resolve()
            hits_cache = b == c or c in b.parents or b in c.parents
            self.assertIn("lanes cache" if hits_cache else "lanes install", msg)

    def test_drive_relative_add_dir_is_refused_on_windows(self):
        with mock.patch.object(runner.compat, "WINDOWS", True):
            for bad in ("D:build", "\\foo", "/foo"):
                self.assertIn("fully qualified path", self.die(2, add_dirs=[bad]))
            for ok in ("D:\\build", "D:/build", "\\\\srv\\share\\x"):
                self.assertIn("not a directory", self.die(2, add_dirs=[ok]))  # passes the form check


class PreambleTests(RunnerCase):
    def test_preamble_limits_writes_not_reads(self):
        self.assertNotIn("Work only inside", runner.PREAMBLE)
        self.assertIn("Write only inside the current directory", runner.PREAMBLE)
        self.assertIn("read any file or directory the task names", runner.PREAMBLE)

    def test_rg_hint_only_when_rg_is_missing_and_names_the_platforms_tools(self):
        with mock.patch.object(runner.compat, "which", return_value=None):
            with mock.patch.object(runner.compat, "WINDOWS", True):
                self.assertIn("use Select-String, findstr or git grep", runner.preamble())
            with mock.patch.object(runner.compat, "WINDOWS", False):
                self.assertIn("use grep or git grep", runner.preamble())
                self.assertNotIn("Select-String", runner.preamble())
            self.assertTrue(runner.preamble().startswith(runner.PREAMBLE))
        with mock.patch.object(runner.compat, "which", return_value="/usr/bin/rg"):
            self.assertEqual(runner.preamble(), runner.PREAMBLE)

    def test_job_prompt_carries_the_hint(self):
        with mock.patch.object(runner.compat, "which", return_value=None):
            jid = self.start()
        self.assertIn("`rg` is not installed", (state.CACHE_DIR() / "jobs" / jid / "prompt.txt").read_text())


class InventoryLockTests(RunnerCase):
    def test_concurrent_exhaustion_marks_both_survive(self):
        """I5: _mark_exhausted is a locked read-modify-write; a slow write must not eat another mark."""
        self.inv(P("a", "kimi"), P("b", "kimi"), P("c", "kimi"))
        real = state.write_inventory

        def slow(inv):
            time.sleep(0.1)  # widen the race window
            real(inv)

        with mock.patch.object(state, "write_inventory", slow):
            ts = [threading.Thread(target=runner._mark_exhausted, args=(x,)) for x in "abc"]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        pools = state.read_inventory(None)["pools"]
        self.assertEqual({k: v["status"] for k, v in pools.items()}, {"a": "exhausted", "b": "exhausted", "c": "exhausted"})


class AnswerTests(RunnerCase):
    """A1: an exit-0 run that produced no answer is not a success."""

    def setUp(self):
        super().setUp()
        self.inv(P("google:gemini", "agy"), P("anthropic", "claude"), P("kimi", "kimi"))

    def run_agy(self, mode, lane=AGY):
        os.environ["STUB_MODE"] = mode
        with mock.patch.object(discover, "read_pool_windows", return_value=None):
            return self.meta(self.start(lane))

    def test_empty_answer_is_failed(self):
        m = self.run_agy("empty")
        self.assertEqual((m["status"], m["rc"], m["failure"]), ("failed", 0, "empty answer"))
        self.assertIn("empty answer", m["note"])
        self.assertEqual(self.row(m["job"])["status"], "failed")
        claude = {"pool": "anthropic", "cli": "claude", "provider": None, "model": "sonnet", "effort": "low"}
        self.assertEqual(self.run_agy("empty", claude)["status"], "failed")  # any answer_field adapter

    def test_denied_actions_are_named_and_a_denied_empty_answer_fails(self):
        m = self.run_agy("denied")
        self.assertEqual(m["status"], "failed")
        self.assertIn("tools denied: read_file", m["note"])
        self.assertIn("empty answer", m["note"])
        self.assertNotIn("/secret/path", json.dumps(m))  # action names only, never targets

    def test_denied_actions_with_an_answer_fail_because_the_turn_was_cut_short(self):
        m = self.run_agy("denied_answer")
        self.assertEqual((m["status"], m["note"], m["failure"]),
                         ("failed", "tools denied: command", "cut short: tools denied"))

    def test_adapters_without_answer_field_are_unaffected(self):
        os.environ["STUB_MODE"] = "nowrite"  # kimi prints "done"
        self.assertEqual(self.meta(self.start())["status"], "done")

    def test_agy_read_grants_only_the_working_directory(self):
        """A1: read mode names its read-only grant in --settings and never skips permissions."""
        pf = self.prompt()
        wd = '/tmp/we"ird dir'
        argv, _ = runner.build_argv(ADAPTERS["agy"], AGY, "read", pf, self.tmp / "o", 60, cwd=wd)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        cfg = json.loads(argv[argv.index("--settings") + 1])
        # an unmatched tool asks, and headless agy ends the turn with an empty answer; a deny rule
        # returns an error the model reads, so it falls back to its file tools
        self.assertEqual(cfg, {"permissions": {"allow": [f"read_file({wd})"], "deny": ["command(*)"]}})
        argv, _ = runner.build_argv(ADAPTERS["agy"], AGY, "write", pf, self.tmp / "o", 60, cwd=wd)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("read_file", " ".join(argv))
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"permissions": {"deny": ["command(*)"]}})
        argv, _ = runner.build_argv(ADAPTERS["agy"], AGY, "write_shell", pf, self.tmp / "o", 60, cwd=wd)
        self.assertNotIn("command(*)", " ".join(argv))  # agy_allow_shell keeps the user's own command rules
        self.assertIn("--settings", ADAPTERS["agy"]["required_flags"])
        self.assertFalse([a for a in argv if "{cwd}" in a])


class LedgerTests(RunnerCase):
    @unittest.skipIf(_platform.WINDOWS, "POSIX file modes; Windows keeps the file in the user's own profile")
    def test_ledger_file_is_private(self):
        """I4"""
        self.start()
        self.assertEqual((state.CACHE_DIR() / "ledger.jsonl").stat().st_mode & 0o777, 0o600)
        (state.CACHE_DIR() / "ledger.jsonl").chmod(0o644)  # an older, world-readable ledger is tightened
        self.start()
        self.assertEqual((state.CACHE_DIR() / "ledger.jsonl").stat().st_mode & 0o777, 0o600)

    def test_ledger_row_has_no_prompt_text_or_email(self):
        os.environ["STUB_MODE"] = "json"
        pf = self.tmp / "p.txt"
        pf.write_text("SECRET-PROMPT-TEXT mail me at boss@example.org")
        jid = runner.start_job(KIMI, "read", pf, cwd=self.tmp, worktree=False, resume=None, bg=False,
                               allow_spend=False, timeout_s=60,
                               meta={"tier": "T1", "kind": "review", "task": "ask boss@example.org"})
        raw = (state.CACHE_DIR() / "ledger.jsonl").read_text()
        for bad in ("SECRET-PROMPT-TEXT", "boss@example.org", "ANSWER"):
            self.assertNotIn(bad, raw)
        r = self.row(jid)
        for k, v in dict(pool="kimi", cli="kimi", model="k3", tier="T1", kind="review", mode="read",
                         rc=0, status="done", worktree=None, outcome=None).items():
            self.assertEqual(r[k], v, k)
        self.assertIn("<email>", r["task"])
        self.assertNotIn("delta", r)  # kimi has no quota reader: omitted, not None
        self.assertIsInstance(r["duration_s"], float)

    def windows(self, *used):
        it = iter(used)
        return lambda *a, **k: [quota.Window("5h", next(it), NOW + 3600, 300),
                                quota.Window("weekly", 50.0, NOW + 86400, 10080)]

    def test_delta_is_measured_from_quota_before_and_after(self):
        self.inv(P("chatgpt", "codex"))
        with mock.patch.object(discover, "read_pool_windows", side_effect=self.windows(10.0, 12.5)):
            jid = self.start(CODEX)
        d = self.row(jid)["delta"]
        self.assertEqual(d, {"5h": 2.5, "weekly": 0.0})
        self.assertTrue(all(type(v) is float for v in d.values()))

    def test_delta_omitted_when_jobs_overlap_or_quota_unreadable(self):
        self.inv(P("chatgpt", "codex"))
        other = state.CACHE_DIR() / "jobs" / "20200101-000000-aaaa"
        other.mkdir(parents=True)
        (other / "meta.json").write_text(json.dumps({"job": "x", "pool": "chatgpt", "status": "running",
                                                      "started": NOW - 5, "pid": os.getpid()}))
        with mock.patch.object(discover, "read_pool_windows", side_effect=self.windows(10.0, 12.5)):
            self.assertNotIn("delta", self.row(self.start(CODEX)))
        (other / "meta.json").write_text(json.dumps({"job": "x", "pool": "chatgpt", "status": "done",
                                                      "started": NOW - 500, "finished": NOW - 400}))
        with mock.patch.object(discover, "read_pool_windows", return_value=None):
            self.assertNotIn("delta", self.row(self.start(CODEX)))
        with mock.patch.object(discover, "read_pool_windows", side_effect=self.windows(10.0, 11.0)):
            self.assertEqual(self.row(self.start(CODEX))["delta"]["5h"], 1.0)  # finished job did not overlap

    def test_reset_window_gives_no_negative_delta(self):
        self.inv(P("chatgpt", "codex"))
        with mock.patch.object(discover, "read_pool_windows", side_effect=self.windows(90.0, 3.0)):
            self.assertNotIn("5h", self.row(self.start(CODEX)).get("delta", {}))

    def test_mark_sets_outcome_and_ledger_reads_back(self):
        jid = self.start()
        runner.mark(jid, "accepted")
        self.assertEqual(self.row(jid)["outcome"], "accepted")
        self.assertEqual([r["job"] for r in runner.ledger()], [jid])
        self.assertEqual(runner.ledger(since=time.time() + 100), [])
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit):
                runner.mark("20200101-000000-dead", "accepted")


if __name__ == "__main__":
    unittest.main()
