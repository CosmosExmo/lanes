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


_WINDOWS_EPOCH_SECONDS = 11_644_473_600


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


def _windows_handle_times(handle):
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not _k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in (created, exited, kernel, user))):
        return None, 0.0
    start, system, app = ((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (created, kernel, user))
    return start, (system + app) / 10_000_000


def _windows_times(pid):
    handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None, 0.0
    try:
        return _windows_handle_times(handle)
    finally:
        _k32.CloseHandle(handle)


def _creation_time(pid):
    if compat.WINDOWS:
        return _windows_times(pid)[0]
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[1].split()
        return int(fields[19])  # field 22, counting from the state in field 3
    except (OSError, IndexError, ValueError):
        try:
            result = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                                    text=True, errors="replace", check=True, env={**os.environ, "LC_ALL": "C"})
            return result.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None


def _ps_snapshot():
    try:
        result = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,time=,comm="],
                                capture_output=True, text=True, errors="replace", check=True)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in result.stdout.splitlines():
        try:
            pid, ppid, pgid, elapsed, name = line.split(maxsplit=4)
            days, sep, clock = elapsed.partition("-")
            seconds = 0.0
            for part in (clock if sep else days).split(":"):
                seconds = seconds * 60 + float(part)
            if sep:
                seconds += int(days) * 86400
            rows.append((int(pid), int(ppid), name, seconds, int(pgid)))
        except ValueError:
            continue
    return rows


def _snapshot():
    return _windows_snapshot() if compat.WINDOWS else _ps_snapshot()


def _forest(roots, excluded=(), identities=None):
    if not roots:
        return []
    rows = _snapshot()
    by_pid = {}
    children = defaultdict(list)
    for row in rows:
        pid, ppid = row[:2]
        by_pid[pid] = row
        children[ppid].append(pid)
    pending = deque((pid, None) for pid in roots if pid in by_pid)
    if not compat.WINDOWS:
        groups = set(roots)
        # Walk group members with absent parents as well. Exclude any group member
        # whose parent chain leads to a rejected PID.
        def eligible(pid):
            visited = set()
            while pid in by_pid and pid not in visited:
                if pid in excluded:
                    return False
                visited.add(pid)
                pid = by_pid[pid][1]
            return pid not in excluded

        pending.extend((pid, None) for pid, _, _, _, pgid in rows if pgid in groups
                       and (not excluded or eligible(pid)))
    seen = set(excluded)
    result = []
    while pending:
        pid, parent_start = pending.popleft()
        if pid in seen:
            continue
        _, ppid, name, cpu_s = by_pid[pid][:4]
        started = None
        if compat.WINDOWS:
            started, cpu_s = _windows_times(pid)
            expected = identities.get(pid) if identities is not None else None
            if expected is not None and started != expected:
                seen.add(pid)
                continue
            if parent_start is not None and started is not None and started < parent_start:
                continue  # the parent PID was reused
        seen.add(pid)
        result.append(dict(pid=pid, ppid=ppid, name=name, cpu_s=cpu_s))
        if not compat.WINDOWS or started is not None:
            pending.extend((child, started) for child in children[pid])
    return result


def tree(root_pid):
    """Return process details, root first, including POSIX group members."""
    return _forest((root_pid,)) if _pid(root_pid) else []


def _set_suspended(pids, stopping, identities=None):
    changed = []
    for pid in dict.fromkeys(pid for pid in pids if _pid(pid)):
        expected = identities.get(pid) if identities is not None else None
        try:
            if compat.WINDOWS:
                # Query and signal through the same handle when the PID has a recorded identity.
                access = 0x0800 if expected is None else 0x1800  # SUSPEND_RESUME | QUERY_LIMITED_INFORMATION
                handle = _k32.OpenProcess(access, False, pid)
                if not handle:
                    continue
                try:
                    if expected is not None and _windows_handle_times(handle)[0] != expected:
                        continue
                    operation = _nt.NtSuspendProcess if stopping else _nt.NtResumeProcess
                    if operation(handle) < 0:
                        continue
                finally:
                    _k32.CloseHandle(handle)
            else:
                if expected is not None and _creation_time(pid) != expected:
                    continue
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
        data = json.loads(compat.read_text(job_dir / "paused.json"))
        if (isinstance(data, dict) and type(data.get("since")) in (int, float)
                and math.isfinite(data["since"]) and isinstance(data.get("pids"), list)):
            pids = {}
            for entry in data["pids"]:
                if _pid(entry):
                    pids[entry] = None  # Records from older versions only contain the PID.
                elif (isinstance(entry, list) and len(entry) == 2 and _pid(entry[0])
                      and (entry[1] is None or type(entry[1]) in (int, str))):
                    pids[entry[0]] = entry[1]
                else:
                    return None
            return {"since": data["since"], "pids": pids}
    except (OSError, ValueError, OverflowError, RecursionError):
        pass
    return None


def _read_total(job_dir):
    try:
        total = float(compat.read_text(job_dir / "paused_total"))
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


def _lock_nowait(file):
    if compat.WINDOWS:
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _own_ancestors():
    parents = {row[0]: row[1] for row in _snapshot()}
    pid = os.getpid()
    if pid not in parents:
        raise ValueError("could not verify the caller's process ancestry")
    seen = set()
    while _pid(pid) and pid not in seen:
        seen.add(pid)
        pid = parents.get(pid)
    return seen


def _has_root(rows, root, wrapper):
    return any(row["pid"] == root and row["ppid"] == wrapper for row in rows)


def pause_job(job_dir, meta):
    """Freeze the current job's verified CLI tree and record the pause under the job lock."""
    job_dir = Path(job_dir)
    with _pause_lock(job_dir):
        try:
            meta = json.loads(compat.read_text(job_dir / "meta.json"))
        except (OSError, ValueError, RecursionError) as e:
            raise ValueError("could not read job metadata") from e
        if not isinstance(meta, dict) or meta.get("status") != "running":
            raise ValueError("job is not running")
        root, wrapper = meta.get("pgid"), meta.get("pid")
        if not _pid(root) or not _pid(wrapper):
            raise ValueError("the job's CLI is gone")
        rows = tree(root)
        if root == wrapper or not _has_root(rows, root, wrapper):
            raise ValueError("the job's CLI is gone")
        created = None
        if compat.WINDOWS:
            created, _ = _windows_times(root)
            started = meta.get("started")
            if (created is None or type(started) not in (int, float)
                    or not (-math.inf < started <= created / 10_000_000 - _WINDOWS_EPOCH_SECONDS + 5)):
                raise ValueError("the job's CLI is gone")
        seen = _own_ancestors() | {wrapper}
        if root in seen:
            raise ValueError("the job's CLI is gone")
        paused = _read_pause(job_dir)
        if paused is not None:
            return {"since": paused["since"], "pids": list(paused["pids"])}
        since = time.time()
        recorded = {}
        try:
            while True:
                pids = [row["pid"] for row in rows if row["pid"] not in seen]
                if not pids:
                    break
                seen.update(pids)
                identities = {pid: created if pid == root and compat.WINDOWS else _creation_time(pid)
                              for pid in pids}
                stopped = _set_suspended(pids, True, identities)
                recorded.update((pid, identities[pid]) for pid in stopped)
                # Catch children spawned between taking the snapshot and stopping their parents.
                rows = tree(root)
                if not _has_root(rows, root, wrapper) or (compat.WINDOWS and _windows_times(root)[0] != created):
                    raise ValueError("the job's CLI is gone")
            if not recorded:
                raise ValueError("could not suspend the job's CLI")
            _write_atomic(job_dir / "paused.json", json.dumps({"since": since, "pids": list(recorded.items())}))
        except BaseException:
            if recorded:
                _set_suspended(recorded, False, recorded)
            raise
        return {"since": since, "pids": list(recorded)}


def resume_job(job_dir):
    """Thaw the recorded processes and their current descendants, returning total paused seconds."""
    job_dir = Path(job_dir)
    with _pause_lock(job_dir):
        paused = _read_pause(job_dir)
        previous = _read_total(job_dir)
        if paused is None:
            return previous
        recorded = paused["pids"]
        rejected = {pid for pid, created in recorded.items()
                    if created is not None and _creation_time(pid) != created}
        pids = [pid for pid in recorded if pid not in rejected]
        descendants = _forest(pids, excluded=rejected, identities=recorded)
        all_pids = dict.fromkeys([*pids, *(row["pid"] for row in descendants)])
        _set_suspended(list(all_pids), False, recorded)
        total = previous + max(0.0, time.time() - paused["since"])
        total_file = job_dir / "paused_total"
        _write_atomic(total_file, str(total))
        try:
            compat._retry((job_dir / "paused.json").unlink)
        except OSError:
            _write_atomic(total_file, str(previous))
            raise
        return total


def clear_stale(job_dir):
    """Resume any recorded pause and fold its elapsed time into the job's total."""
    return resume_job(job_dir)


def _seconds(job_dir, now):
    paused = _read_pause(job_dir)
    total = _read_total(job_dir)
    if paused is not None:
        now = time.time() if now is None else now
        total += max(0.0, now - paused["since"])
    return total


def paused_seconds(job_dir, now=None):
    """Return cumulative pause seconds without waiting for the pause lock."""
    job_dir = Path(job_dir)
    try:
        # Read both files together when a resume may be moving the current pause into the total.
        with (job_dir / "paused.lock").open("r+b") as file:
            _lock_nowait(file)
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
