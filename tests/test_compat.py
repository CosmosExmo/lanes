"""compat: the platform seams. Runs on POSIX and Windows; Windows-only cases skip elsewhere."""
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from lanelib import compat, selftest, state

WIN = os.name == "nt"


class CompatCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def test_alive_never_kills(self):
        # On Windows os.kill(pid, 0) terminates the process; compat.alive must only look.
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertTrue(compat.alive(p.pid))
        time.sleep(0.3)
        self.assertIsNone(p.poll(), "alive() must not end the process")
        p.kill()
        p.wait()
        self.assertFalse(compat.alive(p.pid))

    @unittest.skipUnless(WIN, "POSIX: test_runner covers killpg; an orphan zombie stays alive() without an init")
    def test_kill_tree_reaches_grandchild(self):
        pidfile = self.d / "gc.pid"
        code = ("import subprocess, sys, time; "
                "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                f"open({str(pidfile)!r}, 'w').write(str(c.pid)); time.sleep(60)")
        p = compat.popen_group([sys.executable, "-c", code], stdin=subprocess.DEVNULL)
        end = time.monotonic() + 20
        while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < end:
            time.sleep(0.05)
        gc = int(pidfile.read_text())
        self.assertTrue(compat.alive(gc))
        compat.kill_tree(p.pid, p)
        p.wait(10)
        end = time.monotonic() + 10
        while compat.alive(gc) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(compat.alive(gc), "the grandchild must die with the group")

    @unittest.skipUnless(WIN, "Windows only: POSIX relies on the reaper's killpg instead")
    def test_agent_dies_with_killed_wrapper(self):
        # the runner's guarantee: if lanes itself is killed hard, its write-capable agent does not live on
        pidfile = self.d / "agent.pid"
        scripts = str(Path(compat.__file__).resolve().parents[1])
        code = ("import sys, time, subprocess; sys.path.insert(0, sys.argv[1]); from lanelib import compat; "
                "p = compat.popen_group([sys.executable, '-c', 'import time; time.sleep(60)'], "
                "stdin=subprocess.DEVNULL); open(sys.argv[2], 'w').write(str(p.pid)); time.sleep(60)")
        w = subprocess.Popen([sys.executable, "-c", code, scripts, str(pidfile)])
        end = time.monotonic() + 20
        while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < end:
            time.sleep(0.05)
        agent = int(pidfile.read_text())
        self.assertTrue(compat.alive(agent))
        w.kill()  # TerminateProcess: no cleanup code runs in the wrapper
        w.wait()
        end = time.monotonic() + 10
        while compat.alive(agent) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(compat.alive(agent), "the agent must die with its wrapper")

    def test_exclusive_lock_serializes(self):
        path = self.d / "x.lock"
        order = []

        def worker(tag):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                with compat.exclusive(fd):
                    order.append(tag + "+")
                    time.sleep(0.2)
                    order.append(tag + "-")
            finally:
                os.close(fd)

        ts = [threading.Thread(target=worker, args=(t,)) for t in "ab"]
        for t in ts:
            t.start()
        for t in ts:
            t.join(15)
        self.assertEqual(len(order), 4)
        self.assertEqual(order[0][0], order[1][0], f"critical sections overlapped: {order}")

    def test_devnull_opens(self):
        with open(compat.DEVNULL, "rb") as f:
            self.assertEqual(f.read(), b"")

    def test_resolve_argv_passthrough(self):
        self.assertEqual(compat.resolve_argv([]), [])
        self.assertEqual(compat.resolve_argv(["no-such-binary-xyz", "a"]), ["no-such-binary-xyz", "a"])

    @unittest.skipUnless(WIN, "Windows only")
    def test_resolve_npm_shim_runs_node_script(self):
        # an npm-style .cmd shim: resolve_argv must run its script with node, never through cmd.exe
        bindir = self.d / "bin"
        (bindir / "node_modules" / "fake" / "bin").mkdir(parents=True)
        script = bindir / "node_modules" / "fake" / "bin" / "fake.js"
        script.write_text("")
        (bindir / "fakecli.cmd").write_text(
            '@ECHO off\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n'
            '  SET "_prog=node"\r\n)\r\nendLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
            '"%dp0%\\node_modules\\fake\\bin\\fake.js" %*\r\n')
        (bindir / "node.exe").write_bytes(b"")  # a local node.exe wins, as in the real shim
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        argv = compat.resolve_argv(["fakecli", 'say "hi"\nline2'])
        self.assertEqual(Path(argv[0]).name.lower(), "node.exe")
        self.assertEqual(Path(argv[1]), script)
        self.assertEqual(argv[2], 'say "hi"\nline2')

    @unittest.skipUnless(WIN, "Windows only")
    def test_batch_wrappers_never_get_a_prompt(self):
        bindir = self.d / "bin"
        bindir.mkdir()
        (bindir / "evil.cmd").write_text("@echo off\r\necho %*\r\n")
        (bindir / "ok.cmd").write_text('@ECHO off\r\nSET "_prog=node"\r\n"%_prog%"  "%dp0%\\node_modules\\ok\\cli" %*\r\n')
        (bindir / "node_modules" / "ok").mkdir(parents=True)
        (bindir / "node_modules" / "ok" / "cli").write_text("")  # an extensionless bin still runs with node
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        self.assertIn("batch-file wrapper", compat.launcher_problem(["evil", "x & del y"]))
        self.assertIsNone(compat.launcher_problem(["ok", "x & del y"]))
        self.assertEqual(Path(compat.resolve_argv(["ok", "p"])[1]).name, "cli")
        self.assertIn("too long", compat.launcher_problem(["ok", "x" * 40000]))
        self.assertIn("too long", compat.launcher_problem(["ok", "\U0001F600" * 17000]))  # UTF-16 units

    @unittest.skipUnless(WIN, "Windows only")
    def test_shim_to_native_exe_runs_the_exe(self):
        bindir = self.d / "bin"
        (bindir / "node_modules" / "nat" / "bin").mkdir(parents=True)
        exe = bindir / "node_modules" / "nat" / "bin" / "nat.exe"
        exe.write_bytes(b"")
        (bindir / "nat.cmd").write_text('@ECHO off\r\n"%dp0%\\node_modules\\nat\\bin\\nat.exe"   %*\r\n')
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        self.assertEqual(compat.resolve_argv(["nat", "a & b"]), [str(exe.resolve()), "a & b"])
        self.assertIsNone(compat.launcher_problem(["nat", "a & b"]))

    @unittest.skipUnless(WIN, "Windows only")
    def test_batch_wrapper_allowed_without_prompt_in_argv(self):
        bindir = self.d / "bin"
        bindir.mkdir()
        (bindir / "plain.cmd").write_text("@echo off\r\necho %*\r\n")
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        self.assertIsNone(compat.launcher_problem(["plain", "--print"], has_prompt=False))
        self.assertIsNotNone(compat.launcher_problem(["plain", "--print"]))
        self.assertIsNotNone(compat.launcher_problem(["plain", "--model", "x&calc"], has_prompt=False))

    @unittest.skipUnless(WIN, "Windows only: POSIX reads config.json in the locale encoding, as before")
    def test_config_with_bom_or_utf16_is_read(self):
        from lanelib import state
        cfg = self.d / "config.json"
        old = os.environ.get("LANES_CONFIG")
        os.environ["LANES_CONFIG"] = str(cfg)
        self.addCleanup(lambda: os.environ.pop("LANES_CONFIG") if old is None else os.environ.__setitem__("LANES_CONFIG", old))
        for data in (b"\xef\xbb\xbf" + b'{"zz_test": 1}', '{"zz_test": 1}'.encode("utf-16")):
            cfg.write_bytes(data)
            self.assertEqual(state.load_config().get("zz_test"), 1)

    @unittest.skipUnless(WIN, "Windows only")
    def test_shim_node_flags_kept_and_dangling_junction_removed(self):
        bindir = self.d / "bin"
        (bindir / "node_modules" / "fl").mkdir(parents=True)
        (bindir / "node_modules" / "fl" / "cli.js").write_text("")
        (bindir / "fl.cmd").write_text('@ECHO off\r\nSET "_prog=node"\r\n'
                                       '"%_prog%" --max-old-space-size=4096 "%dp0%\\node_modules\\fl\\cli.js" %*\r\n')
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        r = compat.resolve_argv(["fl", "p"])
        self.assertEqual(r[1:], ["--max-old-space-size=4096", str((bindir / "node_modules" / "fl" / "cli.js").resolve()), "p"])
        src, link = self.d / "src", self.d / "link"
        src.mkdir()
        compat.make_dir_link(link, src)
        src.rmdir()  # the junction now dangles; install must still be able to replace it
        compat.remove_link(link)
        self.assertFalse(os.path.lexists(link))

    def test_utc_zone_never_uses_local_offset(self):
        from unittest import mock
        from lanelib import quota
        with mock.patch.object(quota, "ZoneInfo", side_effect=Exception("no tzdata")):
            self.assertEqual(quota._zone("UTC").utcoffset(None).total_seconds(), 0)

    @unittest.skipUnless(WIN, "Windows only")
    def test_which_prefers_pathext(self):
        bindir = self.d / "bin"
        bindir.mkdir()
        (bindir / "tool").write_text("#!/bin/sh\n")  # npm's sh shim, next to the real launcher
        (bindir / "tool.exe").write_bytes(b"")
        old = os.environ["PATH"]
        os.environ["PATH"] = f"{bindir}{os.pathsep}{old}"
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        self.assertEqual(Path(compat.which("tool")).suffix.lower(), ".exe")

    def test_wait_is_interruptible(self):
        # Windows Popen.wait() cannot be broken by Ctrl-C; compat.wait must return control to Python
        import _thread
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        # POSIX needs the real signal: Python 3.15 blocks in kqueue/pidfd, which interrupt_main() does not wake
        ctrl_c = _thread.interrupt_main if WIN else (
            lambda: signal.pthread_kill(threading.main_thread().ident, signal.SIGINT))
        threading.Timer(0.5, ctrl_c).start()
        t = time.monotonic()
        with self.assertRaises(KeyboardInterrupt):
            compat.wait(p, 20)
        self.assertLess(time.monotonic() - t, 5)

    def test_run_captured_timeout_ends_grandchildren(self):
        # a grandchild that keeps the stdout pipe open must not make the timeout hang
        code = ("import subprocess, sys, time; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)")
        t = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            compat.run_captured([sys.executable, "-c", code], 1)
        self.assertLess(time.monotonic() - t, 15)

    @unittest.skipUnless(WIN, "Windows only")
    def test_read_prompt_encodings(self):
        f = self.d / "p.txt"
        text = "Şu işi yap: ğüşıöç"
        for data in (text.encode("utf-16"), b"\xef\xbb\xbf" + text.encode(), text.encode()):
            f.write_bytes(data)
            self.assertEqual(compat.read_prompt(f), text)
        f.write_bytes("a\r\nb\r\n".encode("utf-16"))  # CRLF from PowerShell/Notepad
        self.assertEqual(compat.read_prompt(f), "a\nb\n")
        f.write_bytes(b"a\r\nb\rc")
        self.assertEqual(compat.read_prompt(f), "a\nb\nc")
        f.write_bytes("ğüşıöç".encode("cp1254"))  # ANSI, as Set-Content writes it on a Turkish system
        self.assertNotIn("\ufffd", compat.read_prompt(f)) if compat.ctypes.windll.kernel32.GetACP() == 1254 else None

    @unittest.skipUnless(WIN, "Windows only")
    def test_reexec_child_dies_with_its_parent(self):
        # lanes.py re-runs itself in UTF-8 mode; killing the outer process must end the inner one
        pidfile = self.d / "inner.pid"
        scripts = str(Path(compat.__file__).resolve().parents[1])
        code = ("import sys, time, subprocess; sys.path.insert(0, sys.argv[1]); from lanelib import compat; "
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                "compat.attach_kill_on_close(p); open(sys.argv[2], 'w').write(str(p.pid)); time.sleep(60)")
        w = subprocess.Popen([sys.executable, "-c", code, scripts, str(pidfile)])
        end = time.monotonic() + 20
        while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < end:
            time.sleep(0.05)
        inner = int(pidfile.read_text())
        w.kill()
        w.wait()
        end = time.monotonic() + 10
        while compat.alive(inner) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertFalse(compat.alive(inner))

    @unittest.skipUnless(WIN, "Windows only")
    def test_prompt_survives_exe_argv(self):
        # quotes, newlines and non-ASCII must reach the child byte for byte
        prompt = 'Fix "this" & that | now\nŞimdi çalış: 100% <ok>'
        argv = compat.resolve_argv([sys.executable, "-X", "utf8", "-c",
                                    "import sys; sys.stdout.buffer.write(sys.argv[1].encode())", prompt])
        r = subprocess.run(argv, capture_output=True)
        self.assertEqual(r.stdout.decode("utf-8"), prompt)


class InstallLinkCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.repo = self.d / "repo"
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "SKILL.md").write_text("x")

    def test_dir_link_create_and_idempotent(self):
        target = self.d / "skills" / "lanes"
        self.assertTrue(selftest._link(target, self.repo, self.repo, False).startswith("link"))
        self.assertTrue(compat.is_link(target))
        self.assertTrue((target / "SKILL.md").is_file())
        self.assertIsNone(selftest._link(target, self.repo, self.repo, False))

    def test_real_dir_left_alone(self):
        target = self.d / "skills" / "lanes"
        target.mkdir(parents=True)
        (target / "keep").write_text("k")
        self.assertIn("not a symlink", selftest._link(target, self.repo, self.repo, False))
        self.assertTrue((target / "keep").is_file())

    def test_relink_removes_only_link(self):
        old = self.d / "old_repo"
        old.mkdir()
        (old / "precious").write_text("p")
        target = self.d / "skills" / "lanes"
        target.parent.mkdir(parents=True)
        compat.make_dir_link(target, old)
        # a link into somewhere that is not this repo: foreign, untouched
        self.assertIn("foreign", selftest._link(target, self.repo, self.repo, False))
        compat.remove_link(target)
        self.assertTrue((old / "precious").is_file(), "removing a link must never delete its target")

    @unittest.skipUnless(WIN, "Windows only")
    def test_windows_launchers(self):
        script = self.repo / "scripts" / "lanes.py"
        script.write_text("")
        bindir = self.d / "bin"
        acts = selftest._shims(bindir, script, False)
        self.assertTrue(all(a.startswith("write") for a in acts), acts)
        body = (bindir / "lanes.cmd").read_text()
        self.assertIn("-X utf8", body)
        self.assertIn(" %*", body)
        sh = (bindir / "lanes").read_text()  # for Git Bash, which ignores PATHEXT
        self.assertTrue(sh.startswith("#!/bin/sh"))
        self.assertIn('"$@"', sh)
        self.assertEqual(selftest._shims(bindir, script, False), [None, None])  # idempotent
        (bindir / "lanes.cmd").write_text("@echo someone else's\r\n")
        self.assertIn("not written by lanes", selftest._shims(bindir, script, False)[0])

    @unittest.skipUnless(WIN, "Windows only")
    def test_launchers_actually_run(self):
        # end to end: both launchers start lanes in UTF-8 mode with the arguments intact
        script = self.repo / "scripts" / "lanes.py"
        script.write_text("import sys; print(sys.flags.utf8_mode, sys.argv[1:])")
        bindir = self.d / "b%in"  # a % in the path must survive cmd.exe
        selftest._shims(bindir, script, False)
        r = subprocess.run([str(bindir / "lanes.cmd"), "a b", "c"], capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "1 ['a b', 'c']", r.stderr)
        bash = shutil.which("bash")
        if bash and "git" in bash.lower():
            r = subprocess.run([bash, "-c", f'"$0" "a b" c', (bindir / "lanes").as_posix()], capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "1 ['a b', 'c']", r.stderr)


class StateOnThisPlatformCase(unittest.TestCase):
    def test_ledger_and_lock(self):
        with tempfile.TemporaryDirectory() as t:
            old = os.environ.get("LANES_CACHE")
            os.environ["LANES_CACHE"] = t
            try:
                with state.inventory_lock():
                    state.append_ledger({"job": "j1"})
                self.assertIn('"job": "j1"', (Path(t) / "ledger.jsonl").read_text())
            finally:
                if old is None:
                    os.environ.pop("LANES_CACHE", None)
                else:
                    os.environ["LANES_CACHE"] = old


if __name__ == "__main__":
    unittest.main()
