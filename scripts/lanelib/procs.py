"""Inspect and pause lane children while their wrapper keeps running."""
import contextlib
import json
import math
import os
import signal
import subprocess
import tempfile
import time
from collections import defaultdict, deque
from pathlib import Path

from . import compat


if compat.WINDOWS:
    import ctypes
    from ctypes import wintypes

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.Process32FirstW.argtypes = _k32.Process32NextW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_ProcessEntry),
    ]
    _k32.Process32FirstW.restype = _k32.Process32NextW.restype = wintypes.BOOL
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _k32.GetProcessTimes.restype = wintypes.BOOL

    _nt = ctypes.WinDLL("ntdll")
    _nt.NtSuspendProcess.argtypes = _nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _nt.NtSuspendProcess.restype = _nt.NtResumeProcess.restype = wintypes.LONG


def _pid(value):
    return type(value) is int and 0 < value <= 0xFFFFFFFF


def _windows_snapshot():
    handle = _k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if handle in (None, ctypes.c_void_p(-1).value):
        return []
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        rows = []
        ok = _k32.Process32FirstW(handle, ctypes.byref(entry))
        while ok:
            rows.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile, 0.0))
            ok = _k32.Process32NextW(handle, ctypes.byref(entry))
        return rows
    finally:
        _k32.CloseHandle(handle)


def _windows_times(pid):
    handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None, 0.0
    try:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not _k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, kernel, user))):
            return None, 0.0
        start, system, app = ((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (created, kernel, user))
        return start, (system + app) / 10_000_000
    finally:
        _k32.CloseHandle(handle)


def _ps_snapshot():
    try:
        result = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,time=,comm="],
                                capture_output=True, text=True, errors="replace", check=True)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in result.stdout.splitlines():
        try:
            pid, ppid, elapsed, name = line.split(maxsplit=3)
            days, sep, clock = elapsed.partition("-")
            seconds = 0.0
            for part in (clock if sep else days).split(":"):
                seconds = seconds * 60 + float(part)
            if sep:
                seconds += int(days) * 86400
            rows.append((int(pid), int(ppid), name, seconds))
        except ValueError:
            continue
    return rows


def _forest(roots):
    if not roots:
        return []
    rows = _windows_snapshot() if compat.WINDOWS else _ps_snapshot()
    by_pid = {}
    children = defaultdict(list)
    for row in rows:
        pid, ppid, _, _ = row
        by_pid[pid] = row
        children[ppid].append(pid)
    pending = deque((pid, None) for pid in roots if pid in by_pid)
    seen = set()
    result = []
    while pending:
        pid, parent_start = pending.popleft()
        if pid in seen:
            continue
        _, ppid, name, cpu_s = by_pid[pid]
        started = None
        if compat.WINDOWS:
            started, cpu_s = _windows_times(pid)
            if parent_start is not None and started is not None and started < parent_start:
                continue  # the parent PID was reused
        seen.add(pid)
        result.append(dict(pid=pid, ppid=ppid, name=name, cpu_s=cpu_s))
        pending.extend((child, started) for child in children[pid])
    return result


def tree(root_pid):
    """Return pid, ppid, name and CPU seconds for a process and its descendants, root first."""
    return _forest((root_pid,)) if _pid(root_pid) else []


def _set_suspended(pids, stopping):
    changed = []
    for pid in dict.fromkeys(pid for pid in pids if _pid(pid)):
        try:
            if compat.WINDOWS:
                handle = _k32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
                if not handle:
                    continue
                try:
                    operation = _nt.NtSuspendProcess if stopping else _nt.NtResumeProcess
                    if operation(handle) < 0:
                        continue
                finally:
                    _k32.CloseHandle(handle)
            else:
                os.kill(pid, signal.SIGSTOP if stopping else signal.SIGCONT)
        except (OSError, OverflowError):
            continue
        changed.append(pid)
    return changed


def suspend(pids):
    """Stop accessible processes and return the PIDs successfully signaled."""
    return _set_suspended(pids, True)


def resume(pids):
    """Continue accessible processes, skipping processes that vanished or refused access."""
    _set_suspended(pids, False)


def _read_pause(job_dir):
    try:
        data = json.loads((job_dir / "paused.json").read_text(encoding="utf-8"))
        if (isinstance(data, dict) and type(data.get("since")) in (int, float)
                and math.isfinite(data["since"]) and isinstance(data.get("pids"), list)
                and all(_pid(pid) for pid in data["pids"])):
            return data
    except (OSError, ValueError, OverflowError, RecursionError):
        pass
    return None


def _read_total(job_dir):
    try:
        total = float((job_dir / "paused_total").read_text(encoding="utf-8"))
        if math.isfinite(total) and total >= 0:
            return total
    except (OSError, ValueError):
        pass
    return 0.0


def _write_atomic(path, text):
    file = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    tmp = Path(file.name)
    try:
        with file:
            file.write(text)
        compat.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextlib.contextmanager
def _pause_lock(job_dir):
    # Pause and resume may be called by different processes. Suspend counts are cumulative on Windows.
    with (job_dir / "paused.lock").open("a+b") as file, compat.exclusive(file.fileno()):
        yield


def pause_job(job_dir, meta):
    """Freeze the job's CLI tree and record its pause, or return the pause already on disk."""
    if meta.get("status") != "running":
        raise ValueError("job is not running")
    root, wrapper = meta.get("pgid"), meta.get("pid")
    if not _pid(root) or root == wrapper:
        raise ValueError("job has no CLI process group")
    job_dir = Path(job_dir)
    with _pause_lock(job_dir):
        paused = _read_pause(job_dir)
        if paused is not None:
            return paused
        paused = {"since": time.time(), "pids": []}
        seen = {wrapper}
        try:
            while True:
                pids = [row["pid"] for row in tree(root) if row["pid"] not in seen]
                if not pids:
                    break
                seen.update(pids)
                paused["pids"].extend(suspend(pids))
                # Catch children spawned between taking the snapshot and stopping their parents.
            _write_atomic(job_dir / "paused.json", json.dumps(paused))
        except BaseException:
            resume(paused["pids"])
            raise
        return paused


def resume_job(job_dir):
    """Thaw the recorded processes and their current descendants, returning total paused seconds."""
    job_dir = Path(job_dir)
    if _read_pause(job_dir) is None:
        return _read_total(job_dir)
    with _pause_lock(job_dir):
        paused = _read_pause(job_dir)
        previous = _read_total(job_dir)
        if paused is None:
            return previous
        pids = paused["pids"]
        descendants = _forest(pids)
        resume(list(dict.fromkeys([*pids, *(row["pid"] for row in descendants)])))
        total = previous + max(0.0, time.time() - paused["since"])
        total_file = job_dir / "paused_total"
        _write_atomic(total_file, str(total))
        try:
            compat._retry((job_dir / "paused.json").unlink)
        except OSError:
            _write_atomic(total_file, str(previous))
            raise
        return total


def _seconds(job_dir, now):
    paused = _read_pause(job_dir)
    total = _read_total(job_dir)
    if paused is not None:
        now = time.time() if now is None else now
        total += max(0.0, now - paused["since"])
    return total


def paused_seconds(job_dir, now=None):
    """Return cumulative pause seconds, including any current pause, from the job files."""
    job_dir = Path(job_dir)
    try:
        # Read both files together when a resume may be moving the current pause into the total.
        with (job_dir / "paused.lock").open("r+b") as file, compat.exclusive(file.fileno()):
            return _seconds(job_dir, now)
    except OSError:
        return _seconds(job_dir, now)


def is_paused(job_dir):
    """Report whether the job has a readable pause record."""
    return _read_pause(Path(job_dir)) is not None


def running_jobs(jobs_dir):
    """Return running jobs with live wrappers, augmented with pause state and CLI process trees."""
    jobs = []
    for path in sorted(Path(jobs_dir).glob("*/meta.json")):
        try:
            meta = json.loads(compat.read_text(path))
            if (not isinstance(meta, dict) or meta.get("status") != "running"
                    or not _pid(meta.get("pid")) or not compat.alive(meta["pid"])):
                continue
        except (OSError, ValueError, OverflowError, RecursionError):
            continue
        jobs.append(dict(meta, paused=is_paused(path.parent), procs=tree(meta.get("pgid"))))
    return jobs
