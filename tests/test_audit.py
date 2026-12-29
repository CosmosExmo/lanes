"""No network or live providers. Use the installed runner with both fixture CLIs."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import _platform  # noqa: E402
from lanelib import audit, audit_cli, discover, quota, state  # noqa: E402


class AuditCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.cwd = self.root / "test project"
        self.cwd.mkdir()
        stubs = _platform.stubs_dir()
        patch = mock.patch.dict(os.environ, {
            **_platform.home_env(self.root / "home"),
            "LANES_CONFIG": str(self.root / "settings.json"),
            "LANES_CACHE": str(self.root / "cache"),
            "CODEX_HOME": str(self.root / "codex-home"),
            "STUB_MODE": "json", "STUB_LOG": str(self.root / "calls.log"),
            "PATH": str(stubs) + os.pathsep + os.environ["PATH"]})
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("LANES_DEPTH", None)
        self.cfg = state.CONFIG_PATH()
        self.payload = {"session_id": "s", "cwd": str(self.cwd), "prompt_id": "p", "turn_id": "t",
                        "hook_event_name": "UserPromptSubmit", "prompt": '[audit] Çığ "A"\r\n💡 & %\n'}
        self.inventory()

    def inventory(self, **updates):
        now = time.time()
        pools = {}
        for cli, models in [("codex", ["gpt-6-luna", "gpt-6-sol"]), ("claude", ["sonnet"])]:
            name = audit.POOLS[cli]
            pool = discover.Pool(name, cli, "usable", "subscription", False,
                                 [quota.Window("weekly", 3, now + 604800, 10080)], models, "", now,
                                 access=[dict(cli=cli, provider=None, models=models)]).to_dict()
            if cli == "codex":
                pool.update(updates)
            pools[name] = pool
        state.write_inventory({"pools": pools, "quota_at": now, "checked_at": now, "models_at": now})

    def cli(self, *args, ok=True):
        r = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts/lanes.py"), "audit", *args, "--json"],
                           cwd=self.cwd, capture_output=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0 if ok else 2, r.stderr)
        return json.loads(r.stdout) if ok else r.stderr

    def hook(self, source, **kw):
        r = subprocess.run([sys.executable, "-I", "-X", "utf8", str(ROOT / "hooks/lanes_hook.py"),
                            "audit-" + source], input=json.dumps({**self.payload, **kw}, ensure_ascii=False),
                           cwd=self.cwd, capture_output=True, encoding="utf-8")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["systemMessage"] if r.stdout else None

    def test_off_and_settings(self):
        self.assertFalse(self.cli("status")["routes"])
        self.assertIsNone(self.hook("claude"))
        self.assertFalse(audit.root().exists())
        self.cfg.write_text('{"priority":"below-normal","custom":{"x":42}}')
        self.cli("on", "--from", "claude", "--reviewer", "claude", ok=False)
        self.cli("on", "--from", "codex")
        self.cli("on", "--from", "claude")
        self.assertEqual(len(self.cli("status")["routes"]), 2)
        self.assertEqual(self.cli("off", "--from", "claude")["routes"]["codex"]["reviewer"], "claude")
        self.cli("off")
        self.assertEqual(audit.load(self.cfg), {"priority": "below-normal", "custom": {"x": 42}})
        self.cfg.write_text("{bad")
        self.cli("on", "--from", "codex", ok=False)
        self.assertEqual(self.cfg.read_text(), "{bad")

    def test_global_direction_and_local_opt_out(self):
        self.cli("on", "--global", "--from", "claude", "--diff", ok=False)
        result = self.cli("on", "--global", "--from", "claude", "--mode", "all", "--phase", "final")
        self.assertEqual(result["global_routes"], result["routes"])
        self.assertEqual(list(result["routes"]), ["claude"])
        self.assertIsNone(self.hook("codex", prompt="normal prompt"))
        self.assertIsNone(self.hook("claude", prompt="[no-audit] private"))
        self.assertIn("waiting for Stop", self.hook("claude", prompt="normal prompt"))
        other = self.root / "second"
        other.mkdir()
        self.assertFalse(self.cli("off", "--from", "claude")["routes"])
        self.assertIsNone(self.hook("claude", prompt="normal prompt", prompt_id="p2"))
        self.assertIsNone(audit.route(audit.project(str(self.cwd)), "claude"))
        self.assertFalse(audit.route(audit.project(str(other)), "claude")["diff"])
        self.cli("on", "--from", "claude")
        status = self.cli("off", "--global")
        self.assertFalse(status["global_routes"])
        self.assertEqual(status["routes"]["claude"]["mode"], "marked")
        self.assertIsNone(audit.route(audit.project(str(other)), "claude"))

    def test_codex_registration_merges_only_own_hooks(self):
        p = Path(os.environ["CODEX_HOME"]) / "hooks.json"
        self.assertFalse(self.cli("hooks")["registered"])
        self.assertFalse(p.exists())
        original = {"description": "keep", "hooks": {"Stop": [{"hooks": [{"command": "other"}]}]}}
        audit.save(p, original)
        for _ in range(2):
            self.assertTrue(self.cli("hooks", "--install")["registered"])
        hooks = audit.load(p)["hooks"]
        self.assertEqual(len(hooks["Stop"]), 2)
        self.assertIn("audit-codex", hooks["UserPromptSubmit"][0]["hooks"][0]["command"])
        self.assertFalse(self.cli("hooks", "--remove")["registered"])
        self.assertEqual(audit.load(p), original)

    def test_only_marked_main_turn_in_selected_folder(self):
        self.cli("on", "--from", "claude", "--phase", "final")
        self.assertIsNone(self.hook("codex"))
        for kw in [{"prompt": "please audit with codex"}, {"agent_id": "a"}, {"cwd": str(self.root)},
                   {"prompt": "[no-audit] x"}, {"stop_hook_active": True}]:
            self.assertIsNone(audit.handle("claude", {**self.payload, **kw}))
        with mock.patch.dict(os.environ, LANES_DEPTH="1"):
            self.assertIsNone(self.hook("claude"))
            self.cli("on", "--from", "claude", ok=False)
        self.assertIn("missing", self.hook("claude", prompt_id=None))
        self.assertIn("possible secret", self.hook("claude", prompt="[audit] password=123456789"))
        self.assertFalse(audit.root().exists())
        self.assertIn("Stop", self.hook("claude"))
        self.assertIsNone(self.hook("claude"))
        self.assertIsNone(self.hook("claude", hook_event_name="Stop", prompt_id="other",
                                    last_assistant_message="wrong turn"))
        self.assertEqual(len(self.cli("list")), 1)
        self.assertNotIn("prompt", self.cli("show"))
        self.assertEqual(self.cli("show", "--input")["input"]["prompt"], self.payload["prompt"])

    def test_no_fallback_or_api(self):
        self.cli("on", "--from", "claude", "--mode", "all", "--phase", "final")
        self.assertIsNone(self.hook("claude", prompt="[no-audit] skip"))
        self.assertIsNone(self.hook("claude", prompt="/usage"))
        self.assertIn("waiting", self.hook("claude", prompt="regular question"))
        data = audit.load(next(audit.root().glob("*/request.json")))
        for change in [{"billing": "api"}, {"billing": "unknown"}, {"status": "exhausted"},
                       {"status": "quota_unknown"}, {"windows": []}, {"cli": "other"}]:
            self.inventory(**change)
            self.assertIsNone(audit._choose(data, "T2"))

    def test_changed_login_never_dispatches(self):
        with mock.patch.dict(os.environ, STUB_MODE="api"):
            for source in ("claude", "codex"):
                self.cli("on", "--from", source)
                with mock.patch.object(audit.compat, "popen_group"):
                    message = audit.handle(source, self.payload)
                key = message.split()[-1]
                audit.worker(key, "intent")
                self.assertEqual(audit.load(audit.record(key) / "intent.json")["status"], "skipped")
        self.assertFalse((state.CACHE_DIR() / "jobs").exists())

    def test_watch_shows_report_not_prompt(self):
        self.cli("on", "--from", "claude", "--phase", "final")
        key = self.hook("claude").split()[-1]
        audit.save(audit.record(key) / "final.json", {"report": "independent", "status": "done"})
        out = io.StringIO()
        with mock.patch("time.time_ns", return_value=0), mock.patch("time.sleep", side_effect=KeyboardInterrupt), \
                contextlib.redirect_stdout(out):
            audit_cli._watch(audit.project(self.cwd), True)
        report = json.loads(out.getvalue())
        self.assertEqual((report["id"], report["report"]), (key, "independent"))
        self.assertNotIn("prompt", report)

    def test_sensitive_output_never_dispatched(self):
        self.cli("on", "--from", "codex", "--phase", "final")
        key = self.hook("codex").split()[-1]
        self.assertIn("skipped", self.hook("codex", hook_event_name="Stop",
                                           last_assistant_message="password=123456789"))
        self.assertFalse((audit.record(key) / "result.json").exists())
        self.assertEqual(self.cli("show")["final"]["status"], "skipped")

    def test_background_launch_error_is_visible(self):
        self.cli("on", "--from", "codex")
        with mock.patch.object(audit.compat, "popen_group", side_effect=OSError):
            message = audit.handle("codex", self.payload)
        self.assertIn("failed to start", message)
        self.assertEqual(self.cli("show")["intent"]["status"], "failed")

    def test_disable_during_quota_check(self):
        from lanelib import runner
        self.cli("on", "--from", "claude")
        with mock.patch.object(audit.compat, "popen_group"):
            key = audit.handle("claude", self.payload).split()[-1]
        with mock.patch.object(runner, "_read_quota", side_effect=lambda *a: self.cli("off")), \
                mock.patch.object(runner, "_spawn") as spawn:
            audit.worker(key, "intent")
            spawn.assert_not_called()
        self.assertEqual(self.cli("show")["intent"]["status"], "cancelled")

    def test_cancel_and_disable(self):
        self.cli("on", "--from", "claude")
        with mock.patch.object(audit.compat, "popen_group"):
            audit.handle("claude", self.payload)
        entry = next(audit.root().iterdir())
        self.assertIn("interrupted", self.hook("claude", hook_event_name="Interrupt"))
        self.assertIsNone(self.hook("claude", hook_event_name="Stop", last_assistant_message="ignore"))
        with mock.patch.object(audit, "_choose") as choose:
            audit.worker(entry.name, "intent")
            choose.assert_not_called()
        self.assertEqual(audit.load(entry / "intent.json")["status"], "skipped")
        with mock.patch.object(audit.compat, "popen_group"):
            audit.handle("claude", dict(self.payload, prompt_id="2"))
        other = next(d for d in audit.root().iterdir() if d != entry)
        self.cli("off")
        self.cli("on", "--from", "claude")
        audit.worker(other.name, "intent")
        self.assertEqual(audit.load(other / "intent.json")["status"], "skipped")

    def test_diff_only_when_clean_and_explicit(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.cwd), "-c", "user.name=t", "-c", "user.email=t@example.org",
                            *args], capture_output=True, check=True)
        git("init", "-q")
        f = self.cwd / "abc"
        f.write_text("one\n")
        git("add", "abc")
        git("commit", "-qm", "start")
        self.cli("on", "--from", "claude", "--phase", "final", "--diff")
        self.hook("claude")
        f.write_text("two\n")
        (self.cwd / "scratch").write_text("untracked-data")
        self.assertIsNone(audit._snapshot(str(self.cwd)))
        with mock.patch.object(audit, "_launch") as launch:
            event = dict(self.payload, hook_event_name="Stop", last_assistant_message="done")
            self.assertIn("tracked Git", audit.handle("claude", event))
            self.assertIsNone(audit.handle("claude", event))
            launch.assert_called_once()
        patch = audit.load(next(audit.root().glob("*/result.json")))["diff"]
        self.assertIn("+two", patch)
        self.assertNotIn("untracked-data", patch)

    def test_end_to_end_with_stub_clis(self):
        for source in ("claude", "codex"):
            with self.subTest(source=source):
                self.cli("on", "--from", source)
                # Only the source-specific correlation id is available.
                self.payload["turn_id" if source == "claude" else "prompt_id"] = None
                self.payload["prompt_id" if source == "claude" else "turn_id"] = "turn"
                msg = self.hook(source)
                key = msg.split()[-1]
                self.assertIn(key, self.hook(source, hook_event_name="Stop", last_assistant_message="report"))
                for phase in ("intent", "final"):
                    log = audit.record(key) / (phase + ".json")
                    end = time.monotonic() + 20
                    while time.monotonic() < end and audit.load(log)["status"] in ("queued", "running"):
                        time.sleep(.08)
                    item = audit.load(log)
                    self.assertEqual(item["status"], "done", item)
                    self.assertEqual(item["report"], "ANSWER")
                    self.assertEqual(item["reviewer"], audit.OTHER[source])
                    jd = state.job_dir(item["job"])
                    spec = audit.load(jd / "argv.json")
                    self.assertNotIn("Çığ", str(spec["argv"]))
                    self.assertEqual(spec["stdin"], str(jd / "prompt.txt"))
                    self.assertIn("read-only" if source == "claude" else "--restricted", spec["argv"])
                    sent = json.loads((jd / "prompt.txt").read_text(encoding="utf-8").split("\n", 1)[1])
                    self.assertEqual(sent["prompt"], self.payload["prompt"])
                    self.assertEqual("answer" in sent, phase == "final")
                    self.assertNotIn("diff", sent)
                self.assertEqual(self.cli("show", key)["final"]["report"], "ANSWER")
        self.assertEqual(len(state.read_ledger()), 4)
