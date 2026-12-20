"""Process tree, job pause accounting and child priority on Windows and POSIX."""
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from lanelib import compat, procs


_COUNTER_CHILD = """\
import sys, time
from pathlib import Path
counter, stop = map(Path, sys.argv[1:])
with counter.open("ab", buffering=0) as f:
    while not stop.exists():
        f.write(b"x")
        time.sleep(0.025)
"""

_COUNTER_PARENT = """\
import subprocess, sys
from pathlib import Path
code, counter, stop, pidfile = sys.argv[1:]
child = subprocess.Popen([sys.executable, "-c", code, counter, stop])
try:
    Path(pidfile).write_text(str(child.pid))
    child.wait(timeout=10)
finally:
    if child.poll() is None:
        child.kill()
        child.wait()
"""


class ProcessCase(unittest.TestCase):
    @contextlib.contextmanager
    def counter_tree(self):
        with tempfile.TemporaryDirectory() as d:
            counter, stop, pidfile = (Path(d) / name for name in ("counter", "stop", "pid"))
            argv = [sys.executable, "-c", _COUNTER_PARENT, _COUNTER_CHILD, str(counter), str(stop), str(pidfile)]
            parent = compat.popen_group(argv, stdin=subprocess.DEVNULL)
            try:
                self.wait_for(lambda: counter.exists() and counter.stat().st_size > 0)
                yield parent.pid, int(pidfile.read_text()), counter
            finally:
                stop.touch()
                try:
                    parent.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    compat.kill_tree(parent.pid, parent)
                    parent.wait(timeout=2)
                finally:
                    compat.close_job(parent)

    def wait_for(self, condition, timeout=2):
        end = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= end:
                self.fail("counter did not advance")
            time.sleep(0.02)

    def test_tree_real_parent_and_child(self):
        with self.counter_tree() as (root, child, _):
            rows = procs.tree(root)
            self.assertEqual([row["pid"] for row in rows], [root, child])
            self.assertEqual([row["ppid"] for row in rows], [os.getpid(), root])
            for row in rows:
                self.assertEqual(set(row), {"pid", "ppid", "name", "cpu_s"})
                self.assertIn("python", row["name"].lower())
                self.assertIsInstance(row["cpu_s"], float)
                self.assertGreaterEqual(row["cpu_s"], 0.0)
        self.assertEqual(procs.tree(root), [])
        self.assertEqual(procs.tree(0), [])

    def test_suspend_and_resume_real_tree(self):
        with self.counter_tree() as (root, child, counter):
            pids = [row["pid"] for row in procs.tree(root)]
            try:
                self.assertEqual(procs.suspend(pids), [root, child])
                time.sleep(0.08)  # let a write already in the OS complete
                stopped = counter.stat().st_size
                time.sleep(0.15)
                self.assertEqual(counter.stat().st_size, stopped)
            finally:
                procs.resume(pids)
            self.wait_for(lambda: counter.stat().st_size > stopped)

    def test_posix_tree_parses_times_and_names(self):
        output = "9 1 1-02:03:04 /some tool\n10 9 03:04.50 child\nbad line\n11 1 00:00 outsider\n"
        with mock.patch.object(compat, "WINDOWS", False), mock.patch.object(procs.subprocess, "run") as run:
            run.return_value.stdout = output
            self.assertEqual(procs.tree(9), [
                dict(pid=9, ppid=1, name="/some tool", cpu_s=93784.0),
                dict(pid=10, ppid=9, name="child", cpu_s=184.5),
            ])
            self.assertEqual(run.call_args.args[0], ["ps", "-A", "-o", "pid=,ppid=,time=,comm="])
            run.side_effect = OSError
            self.assertEqual(procs.tree(9), [])

    def test_windows_tree_skips_children_of_previous_pid_owner(self):
        rows = [(1, 0, "root.exe", 0.0), (2, 1, "stale.exe", 0.0), (3, 2, "unrelated.exe", 0.0),
                (4, 1, "live.exe", 0.0), (5, 4, "denied.exe", 0.0)]
        times = {1: (100, 1.5), 2: (99, 4.0), 4: (101, 2.0), 5: (None, 0.0)}
        with (mock.patch.object(compat, "WINDOWS", True),
              mock.patch.object(procs, "_windows_snapshot", return_value=rows),
              mock.patch.object(procs, "_windows_times", side_effect=times.__getitem__)):
            result = procs.tree(1)
        self.assertEqual([(row["pid"], row["cpu_s"]) for row in result], [(1, 1.5), (4, 2.0), (5, 0.0)])

    def test_posix_suspend_and_resume_skip_errors(self):
        with (mock.patch.object(compat, "WINDOWS", False),
              mock.patch.object(procs.signal, "SIGSTOP", 19, create=True),
              mock.patch.object(procs.signal, "SIGCONT", 18, create=True),
              mock.patch.object(procs.os, "kill", side_effect=[None, ProcessLookupError, PermissionError]) as kill):
            self.assertEqual(procs.suspend([1, 2, -1, 3, 1]), [1])
            self.assertEqual(kill.call_args_list, [mock.call(pid, 19) for pid in (1, 2, 3)])
            kill.reset_mock(side_effect=True)
            procs.resume([1, 1, 0])
            kill.assert_called_once_with(1, 18)

    def test_windows_suspend_and_resume_skip_errors(self):
        with (mock.patch.object(compat, "WINDOWS", True),
              mock.patch.object(procs, "_k32", create=True) as kernel,
              mock.patch.object(procs, "_nt", create=True) as native):
            kernel.OpenProcess.side_effect = [11, None, 33, 11]
            native.NtSuspendProcess.side_effect = [0, -1]
            native.NtResumeProcess.return_value = 0
            self.assertEqual(procs.suspend([1, 2, 3]), [1])
            procs.resume([1])
            kernel.OpenProcess.assert_has_calls([mock.call(0x0800, False, pid) for pid in (1, 2, 3, 1)])
            self.assertEqual(kernel.CloseHandle.call_args_list, [mock.call(handle) for handle in (11, 33, 11)])
            native.NtResumeProcess.assert_called_once_with(11)


class JobCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.job = Path(temp.name)
        self.meta = {"status": "running", "pid": 11, "pgid": 22}

    def test_pause_and_resume_accounting(self):
        initial = [dict(pid=pid) for pid in (22, 23, 11)]
        expanded = [*initial, dict(pid=24)]
        with (mock.patch.object(procs, "tree", side_effect=[initial, expanded, expanded, expanded]) as tree,
              mock.patch.object(procs, "suspend", side_effect=[[22], [24], [22, 23, 24]]) as suspend,
              mock.patch.object(procs, "_forest", return_value=[dict(pid=pid) for pid in (22, 24, 25)]) as forest,
              mock.patch.object(procs, "resume") as resume,
              mock.patch.object(procs.time, "time", return_value=100.0) as clock):
            self.assertFalse(procs.is_paused(self.job))
            self.assertEqual(procs.resume_job(self.job), 0.0)
            self.assertEqual(procs.paused_seconds(self.job), 0.0)
            paused = procs.pause_job(str(self.job), self.meta)
            self.assertEqual(paused, {"since": 100.0, "pids": [22, 24]})
            self.assertEqual(json.loads((self.job / "paused.json").read_text()), paused)
            self.assertTrue(procs.is_paused(self.job))
            self.assertEqual(tree.call_args_list, [mock.call(22)] * 3)
            self.assertEqual(suspend.call_args_list, [mock.call([22, 23]), mock.call([24])])
            clock.return_value = 103.0
            self.assertEqual(procs.pause_job(self.job, self.meta), paused)
            self.assertEqual(suspend.call_count, 2)
            self.assertEqual(procs.paused_seconds(self.job), 3.0)
            self.assertEqual(procs.paused_seconds(self.job, now=104.5), 4.5)
            self.assertEqual(procs.paused_seconds(self.job, now=99.0), 0.0)
            clock.return_value = 105.0
            self.assertEqual(procs.resume_job(self.job), 5.0)
            forest.assert_called_once_with([22, 24])
            resume.assert_called_once_with([22, 24, 25])
            self.assertFalse((self.job / "paused.json").exists())
            self.assertFalse(procs.is_paused(self.job))
            self.assertEqual(float((self.job / "paused_total").read_text()), 5.0)
            self.assertEqual(procs.resume_job(self.job), 5.0)
            clock.return_value = 110.0
            tree.side_effect = None
            tree.return_value = expanded
            procs.pause_job(self.job, self.meta)
            self.assertEqual(procs.paused_seconds(self.job, now=112.0), 7.0)
            clock.return_value = 114.0
            self.assertEqual(procs.resume_job(self.job), 9.0)
            self.assertEqual(procs.paused_seconds(self.job, now=140.0), 9.0)

    def test_invalid_pause_metadata(self):
        for meta in ({"status": "done", "pgid": 22}, {"status": "running"},
                     dict(self.meta, pgid=-1), dict(self.meta, pgid=11)):
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                procs.pause_job(self.job, meta)
        self.assertEqual(list(self.job.iterdir()), [])

    def test_pause_rolls_back_when_state_cannot_be_written(self):
        with (mock.patch.object(procs, "tree", return_value=[dict(pid=22)]),
              mock.patch.object(procs, "suspend", return_value=[22]),
              mock.patch.object(procs, "resume") as resume,
              mock.patch.object(compat, "replace", side_effect=PermissionError),
              self.assertRaises(PermissionError)):
            procs.pause_job(self.job, self.meta)
        resume.assert_called_once_with([22])
        self.assertEqual([path.name for path in self.job.iterdir()], ["paused.lock"])

    def test_corrupt_state_treats_only_bad_component_as_zero(self):
        marker, total = self.job / "paused.json", self.job / "paused_total"
        total.write_text("2.5", encoding="utf-8")
        for bad in (b"broken", b"\xff", b"[]", b"{}", b'{"since":NaN,"pids":[]}',
                    b'{"since":1,"pids":[-1]}', b'{"since":1,"pids":null}'):
            with self.subTest(bad=bad):
                marker.write_bytes(bad)
                self.assertEqual(procs.paused_seconds(self.job, now=10.0), 2.5)
                self.assertEqual(procs.resume_job(self.job), 2.5)
                self.assertFalse(procs.is_paused(self.job))
        marker.write_text('{"since":8,"pids":[]}', encoding="utf-8")
        for bad in (b"broken", b"\xff", b"nan", b"inf", b"-10"):
            with self.subTest(bad=bad):
                total.write_bytes(bad)
                self.assertTrue(procs.is_paused(self.job))
                self.assertEqual(procs.paused_seconds(self.job, now=10.0), 2.0)
        self.assertEqual(procs.paused_seconds(self.job / "missing"), 0.0)

    def test_running_jobs_filters_and_annotates(self):
        for name, content in {
            "live": dict(self.meta, pool="first"),
            "starting": dict(self.meta, pid=12, pgid=None),
            "dead": dict(self.meta, pid=13),
            "done": dict(self.meta, status="done"),
            "invalid": dict(self.meta, pid=-1),
            "array": [],
        }.items():
            directory = self.job / name
            directory.mkdir()
            (directory / "meta.json").write_text(json.dumps(content), encoding="utf-8")
        (self.job / "broken").mkdir()
        (self.job / "broken" / "meta.json").write_text("{", encoding="utf-8")
        (self.job / "live" / "paused.json").write_text('{"since":1,"pids":[22]}', encoding="utf-8")
        with (mock.patch.object(compat, "alive", side_effect=lambda pid: pid != 13) as alive,
              mock.patch.object(procs, "_forest", return_value=[dict(pid=22)]) as forest):
            result = procs.running_jobs(self.job)
        self.assertEqual(result, [
            dict(self.meta, pool="first", paused=True, procs=[dict(pid=22)]),
            dict(self.meta, pid=12, pgid=None, paused=False, procs=[]),
        ])
        self.assertEqual(alive.call_args_list, [mock.call(pid) for pid in (13, 11, 12)])
        forest.assert_called_once_with((22,))
        self.assertEqual(procs.running_jobs(self.job / "missing"), [])


class PriorityCase(unittest.TestCase):
    def test_real_child_has_lower_priority(self):
        argv = [sys.executable, "-c", "import time; time.sleep(10)"]
        process = compat.popen_group(argv, priority="below-normal")
        try:
            if compat.WINDOWS:
                import ctypes
                from ctypes import wintypes

                get_priority = ctypes.WinDLL("kernel32").GetPriorityClass
                get_priority.argtypes = [wintypes.HANDLE]
                get_priority.restype = wintypes.DWORD
                self.assertEqual(get_priority(int(process._handle)), 0x4000)
            else:
                parent = os.getpriority(os.PRIO_PROCESS, 0)
                self.assertEqual(os.getpriority(os.PRIO_PROCESS, process.pid), min(19, parent + 10))
                self.assertEqual(os.getpgid(process.pid), process.pid)
        finally:
            process.kill()
            process.wait(timeout=2)
            compat.close_job(process)

    def test_posix_nice_preserves_session_and_existing_preexec(self):
        preexec = mock.Mock()
        with (mock.patch.object(compat, "WINDOWS", False),
              mock.patch.object(compat.os, "nice", create=True) as nice,
              mock.patch.object(compat.subprocess, "Popen") as popen):
            compat.popen_group(["python"], preexec_fn=preexec)
            popen.assert_called_once_with(["python"], start_new_session=True, preexec_fn=preexec)
            nice.assert_not_called()
            compat.popen_group(["python"], priority="below-normal", preexec_fn=preexec)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            popen.call_args.kwargs["preexec_fn"]()
            nice.assert_called_once_with(10)
            preexec.assert_called_once_with()

    def test_windows_detached_fallback_preserves_priority(self):
        with (mock.patch.object(compat, "WINDOWS", True),
              mock.patch.object(compat.subprocess, "Popen", side_effect=[OSError, mock.Mock()]) as popen):
            compat.popen_group(["python"], detached=True, priority="below-normal")
        self.assertEqual(popen.call_args_list, [
            mock.call(["python"], creationflags=0x09004200),
            mock.call(["python"], creationflags=0x08004200),
        ])

    def test_unknown_priority_is_rejected_before_spawning(self):
        with mock.patch.object(compat.subprocess, "Popen") as popen, self.assertRaises(ValueError):
            compat.popen_group(["python"], priority="invalid")
        popen.assert_not_called()
