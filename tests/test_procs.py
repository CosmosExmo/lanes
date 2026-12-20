"""Process tree, job pause accounting and child priority on Windows and POSIX."""
import contextlib
import json
import os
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
            # Windows may add helpers such as conhost.exe to the tree: check the two processes we started
            rows = [row for row in rows if row["pid"] in (root, child)]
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
        output = ("9 1 9 1-02:03:04 /some tool\n10 9 9 03:04.50 child\n"
                  "bad line\n11 1 11 00:00 outsider\n12 1 9 00:02 orphan\n13 12 13 00:03 descendant\n")
        with mock.patch.object(compat, "WINDOWS", False), mock.patch.object(procs.subprocess, "run") as run:
            run.return_value.stdout = output
            self.assertEqual(procs.tree(9), [
                dict(pid=9, ppid=1, name="/some tool", cpu_s=93784.0),
                dict(pid=10, ppid=9, name="child", cpu_s=184.5),
                dict(pid=12, ppid=1, name="orphan", cpu_s=2.0),
                dict(pid=13, ppid=12, name="descendant", cpu_s=3.0),
            ])
            self.assertEqual(run.call_args.args[0], ["ps", "-A", "-o", "pid=,ppid=,pgid=,time=,comm="])
            run.return_value.stdout = "\n".join(output.splitlines()[2:])
            self.assertEqual([row["pid"] for row in procs.tree(9)], [12, 13])
            run.side_effect = OSError
            self.assertEqual(procs.tree(9), [])

    def test_windows_tree_skips_children_of_previous_pid_owner(self):
        rows = [(1, 0, "root.exe", 0.0), (2, 1, "stale.exe", 0.0), (3, 2, "unrelated.exe", 0.0),
                (4, 1, "live.exe", 0.0), (5, 4, "denied.exe", 0.0), (6, 5, "unverified.exe", 0.0)]
        times = {1: (100, 1.5), 2: (99, 4.0), 4: (101, 2.0), 5: (None, 0.0)}
        with (mock.patch.object(compat, "WINDOWS", True),
              mock.patch.object(procs, "_windows_snapshot", return_value=rows),
              mock.patch.object(procs, "_windows_times", side_effect=times.__getitem__)):
            result = procs.tree(1)
            recycled_root = procs._forest([1], identities={1: 99})
        self.assertEqual([(row["pid"], row["cpu_s"]) for row in result], [(1, 1.5), (4, 2.0), (5, 0.0)])
        self.assertEqual(recycled_root, [])

    def test_posix_creation_time_reads_proc_stat_and_falls_back_to_ps(self):
        fields = b" ".join([b"S", *([b"0"] * 18), b"654321", b"0"])
        with (mock.patch.object(compat, "WINDOWS", False),
              mock.patch.object(Path, "read_bytes", return_value=b"12 (command with ) and space) " + fields) as read,
              mock.patch.object(procs.subprocess, "run") as run):
            self.assertEqual(procs._creation_time(12), 654321)
            run.assert_not_called()
            read.side_effect = FileNotFoundError
            run.return_value.stdout = "Sun Dec 20 22:46:09 2026\n"
            self.assertEqual(procs._creation_time(12), "Sun Dec 20 22:46:09 2026")
            self.assertEqual(run.call_args.args[0], ["ps", "-p", "12", "-o", "lstart="])
            run.side_effect = FileNotFoundError
            self.assertIsNone(procs._creation_time(12))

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

    def test_windows_resume_checks_identity_on_the_signaling_handle(self):
        with (mock.patch.object(compat, "WINDOWS", True),
              mock.patch.object(procs, "_k32", create=True) as kernel,
              mock.patch.object(procs, "_nt", create=True) as native,
              mock.patch.object(procs, "_windows_handle_times", side_effect=[(250, 0), (300, 0)]) as times):
            kernel.OpenProcess.side_effect = [11, 22]
            native.NtResumeProcess.return_value = 0
            self.assertEqual(procs._set_suspended([1, 2], False, {1: 200, 2: 300}), [2])
        self.assertEqual(kernel.OpenProcess.call_args_list,
                         [mock.call(0x1800, False, 1), mock.call(0x1800, False, 2)])
        self.assertEqual(times.call_args_list, [mock.call(11), mock.call(22)])
        native.NtResumeProcess.assert_called_once_with(22)


class JobCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.job = Path(temp.name)
        self.meta = {"status": "running", "pid": 11, "pgid": 22, "started": 90.0}
        self.write_meta(self.meta)
        self.created = (11_644_473_600 + 90) * 10_000_000
        times = mock.patch.object(procs, "_windows_times", return_value=(self.created, 0))
        times.start()
        self.addCleanup(times.stop)

    def write_meta(self, meta):
        (self.job / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    def test_pause_and_resume_accounting(self):
        initial = [dict(pid=22, ppid=11), dict(pid=23, ppid=22), dict(pid=11, ppid=1)]
        expanded = [*initial, dict(pid=24)]
        with (mock.patch.object(procs, "tree", side_effect=[initial, expanded, expanded, expanded]) as tree,
              mock.patch.object(procs, "_forest", return_value=[dict(pid=pid) for pid in (22, 24, 25)]) as forest,
              mock.patch.object(procs, "_creation_time", return_value=self.created),
              mock.patch.object(procs, "_set_suspended", side_effect=[[22], [24], [], [22, 23, 24], []]) as signal_processes,
              mock.patch.object(procs.time, "time", return_value=100.0) as clock):
            self.assertFalse(procs.is_paused(self.job))
            self.assertEqual(procs.resume_job(self.job), 0.0)
            self.assertEqual(procs.paused_seconds(self.job), 0.0)
            paused = procs.pause_job(str(self.job), self.meta)
            self.assertEqual(paused, {"since": 100.0, "pids": [22, 24]})
            self.assertEqual(json.loads((self.job / "paused.json").read_text()),
                             {"since": 100.0, "pids": [[22, self.created], [24, self.created]]})
            self.assertTrue(procs.is_paused(self.job))
            self.assertEqual(tree.call_args_list, [mock.call(22)] * 3)
            self.assertEqual(signal_processes.call_args_list, [mock.call([22, 23], True, {22: self.created, 23: self.created}),
                                                               mock.call([24], True, {24: self.created})])
            clock.return_value = 103.0
            self.assertEqual(procs.pause_job(self.job, self.meta), paused)
            self.assertEqual(signal_processes.call_count, 2)
            self.assertEqual(procs.paused_seconds(self.job), 3.0)
            self.assertEqual(procs.paused_seconds(self.job, now=104.5), 4.5)
            self.assertEqual(procs.paused_seconds(self.job, now=99.0), 0.0)
            clock.return_value = 105.0
            self.assertEqual(procs.resume_job(self.job), 5.0)
            recorded = {22: self.created, 24: self.created}
            forest.assert_called_once_with([22, 24], excluded=set(), identities=recorded)
            self.assertEqual(signal_processes.call_args, mock.call([22, 24, 25], False, recorded))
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
                     dict(self.meta, pgid=-1), dict(self.meta, pgid=11), dict(self.meta, pgid=[])):
            self.write_meta(meta)
            with self.subTest(meta=meta), self.assertRaises(ValueError):
                procs.pause_job(self.job, self.meta)
        self.assertFalse((self.job / "paused.json").exists())

    def test_pause_rereads_meta_under_lock_and_checks_wrapper(self):
        active = False

        @contextlib.contextmanager
        def lock(job_dir):
            nonlocal active
            self.assertEqual(job_dir, self.job)
            self.write_meta(dict(self.meta, pgid=33))
            active = True
            yield
            active = False

        read = compat.read_text

        def checked_read(path):
            self.assertTrue(active)
            return read(path)

        for rows in ([], [dict(pid=33, ppid=12)]):
            with (mock.patch.object(procs, "_pause_lock", side_effect=lock),
                  mock.patch.object(compat, "read_text", side_effect=checked_read) as reads,
                  mock.patch.object(procs, "tree", return_value=rows) as tree,
                  mock.patch.object(procs, "_set_suspended") as signal_processes,
                  self.assertRaisesRegex(ValueError, "the job's CLI is gone")):
                procs.pause_job(self.job, self.meta)
            tree.assert_called_once_with(33)
            reads.assert_called_once_with(self.job / "meta.json")
            signal_processes.assert_not_called()
        self.assertFalse((self.job / "paused.json").exists())

    def test_pause_windows_rejects_reused_root_pid(self):
        with (mock.patch.object(compat, "WINDOWS", True),
              mock.patch.object(procs, "_pause_lock", return_value=contextlib.nullcontext()),
              mock.patch.object(procs, "_own_ancestors", return_value=set()),
              mock.patch.object(procs, "tree", return_value=[dict(pid=22, ppid=11)]),
              mock.patch.object(procs, "_set_suspended", return_value=[22]) as signal_processes):
            for created in (None, (11_644_473_600 + 84) * 10_000_000):
                with (mock.patch.object(procs, "_windows_times", return_value=(created, 0)),
                      self.assertRaisesRegex(ValueError, "the job's CLI is gone")):
                    procs.pause_job(self.job, self.meta)
            signal_processes.assert_not_called()
            with mock.patch.object(procs, "_windows_times", return_value=((11_644_473_600 + 85) * 10_000_000, 0)):
                self.assertEqual(procs.pause_job(self.job, self.meta)["pids"], [22])

    def test_pause_rechecks_root_on_each_snapshot_and_rolls_back(self):
        initial = [dict(pid=22, ppid=11)]
        for windows, ppid, created in ((False, 99, self.created), (True, 11, self.created + 1)):
            expanded = [dict(pid=22, ppid=ppid), dict(pid=23, ppid=22)]
            with (self.subTest(windows=windows), mock.patch.object(compat, "WINDOWS", windows),
                  mock.patch.object(procs, "_pause_lock", return_value=contextlib.nullcontext()),
                  mock.patch.object(procs, "_own_ancestors", return_value=set()),
                  mock.patch.object(procs, "tree", side_effect=[initial, expanded]) as tree,
                  mock.patch.object(procs, "_windows_times", side_effect=[(self.created, 0), (created, 0)]),
                  mock.patch.object(procs, "_creation_time", return_value=self.created),
                  mock.patch.object(procs, "_set_suspended", side_effect=[[22], []]) as signal_processes,
                  self.assertRaisesRegex(ValueError, "the job's CLI is gone")):
                procs.pause_job(self.job, self.meta)
            self.assertEqual(tree.call_args_list, [mock.call(22), mock.call(22)])
            recorded = {22: self.created}
            self.assertEqual(signal_processes.call_args_list,
                             [mock.call([22], True, recorded), mock.call(recorded, False, recorded)])
            self.assertFalse((self.job / "paused.json").exists())

    def test_pause_protects_self_and_ancestors_and_requires_a_suspension(self):
        rows = [dict(pid=22, ppid=11), dict(pid=33, ppid=22), dict(pid=os.getpid(), ppid=44), dict(pid=44, ppid=55)]
        snapshot = [(os.getpid(), 44, "self", 0), (44, 55, "ancestor", 0), (55, 0, "ancestor", 0)]
        with (mock.patch.object(procs, "tree", return_value=rows),
              mock.patch.object(procs, "_snapshot", return_value=snapshot),
              mock.patch.object(procs, "_creation_time", return_value=self.created),
              mock.patch.object(procs, "_set_suspended", return_value=[]) as signal_processes,
              self.assertRaisesRegex(ValueError, "could not suspend")):
            procs.pause_job(self.job, self.meta)
        signal_processes.assert_called_once_with([22, 33], True, {22: self.created, 33: self.created})
        self.assertFalse((self.job / "paused.json").exists())

    def test_pause_rolls_back_when_state_cannot_be_written(self):
        with (mock.patch.object(procs, "tree", return_value=[dict(pid=22, ppid=11)]),
              mock.patch.object(procs, "_creation_time", return_value=self.created),
              mock.patch.object(procs, "_set_suspended", side_effect=[[22], []]) as signal_processes,
              mock.patch.object(compat, "replace", side_effect=PermissionError),
              self.assertRaises(PermissionError)):
            procs.pause_job(self.job, self.meta)
        recorded = {22: self.created}
        self.assertEqual(signal_processes.call_args_list,
                         [mock.call([22], True, recorded), mock.call(recorded, False, recorded)])
        self.assertEqual(sorted(path.name for path in self.job.iterdir()), ["meta.json", "paused.lock"])

    def test_resume_reads_state_only_after_lock_and_clear_stale_accounts_once(self):
        marker = self.job / "paused.json"
        total = self.job / "paused_total"
        locked = False

        @contextlib.contextmanager
        def lock(job_dir):
            nonlocal locked
            self.assertEqual(job_dir, self.job)
            locked = True
            try:
                yield
            finally:
                locked = False

        read = compat.read_text
        reads = []

        def checked_read(path):
            self.assertTrue(locked)
            reads.append(path)
            return read(path)

        marker.write_text('{"since": 100, "pids": [22]}')
        total.write_text("4.5")
        with (mock.patch.object(procs, "_pause_lock", side_effect=lock),
              mock.patch.object(compat, "read_text", side_effect=checked_read),
              mock.patch.object(procs, "_forest", return_value=[]),
              mock.patch.object(procs, "_set_suspended") as signal_processes,
              mock.patch.object(procs.time, "time", return_value=103)):
            self.assertEqual(procs.clear_stale(self.job), 7.5)
            self.assertEqual(procs.clear_stale(self.job), 7.5)
        signal_processes.assert_called_once_with([22], False, {22: None})
        self.assertEqual(reads, [marker, total, marker, total])
        self.assertFalse(marker.exists())
        self.assertEqual(float(total.read_text()), 7.5)

    def test_resume_and_clear_stale_skip_recycled_pids_and_their_descendants(self):
        marker = self.job / "paused.json"
        rows = [(22, 11, "valid", 0, 22), (23, 22, "recycled", 0, 22), (24, 23, "unrelated", 0, 22),
                (25, 22, "child", 0, 22), (26, 1, "unknown-start", 0, 26)]
        for unpause in (procs.resume_job, procs.clear_stale):
            marker.write_text('{"since": 100, "pids": [[22, 2000], [23, 2001], [26, null]]}')
            with (self.subTest(unpause=unpause.__name__),
                  mock.patch.object(compat, "WINDOWS", False),
                  mock.patch.object(procs, "_pause_lock", return_value=contextlib.nullcontext()),
                  mock.patch.object(procs, "_snapshot", return_value=rows),
                  mock.patch.object(procs, "_creation_time", side_effect={22: 2000, 23: 3000}.__getitem__),
                  mock.patch.object(procs.signal, "SIGCONT", 18, create=True),
                  mock.patch.object(procs.os, "kill") as kill):
                unpause(self.job)
            self.assertEqual(kill.call_args_list, [mock.call(pid, 18) for pid in (22, 26, 25)])
            self.assertFalse(marker.exists())

    def test_paused_seconds_does_not_wait_for_held_lock(self):
        (self.job / "paused.json").write_text('{"since": 100, "pids": [22]}')
        completed = threading.Event()
        result = []

        def read():
            result.append(procs.paused_seconds(self.job, now=104))
            completed.set()

        reader = threading.Thread(target=read)
        with (self.job / "paused.lock").open("a+b") as file, compat.exclusive(file.fileno()):
            reader.start()
            returned_under_lock = completed.wait(2)
        reader.join(timeout=2)
        self.assertTrue(returned_under_lock)
        self.assertEqual(result, [4])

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
