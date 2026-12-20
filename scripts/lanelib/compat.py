"""Platform seams: the few process and file calls that differ between POSIX and Windows. Stdlib only.

On POSIX every helper does exactly what the call sites did before this module existed; the Windows
branches only run when os.name == "nt".
"""
import contextlib
import errno
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

WINDOWS = os.name == "nt"

if WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetExitCodeProcess.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.SetInformationJobObject.restype = wintypes.BOOL
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.AssignProcessToJobObject.restype = wintypes.BOOL
    _k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateJobObject.restype = wintypes.BOOL

    class _IO(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _EXTENDED(ctypes.Structure):
        _fields_ = [("Basic", _BASIC), ("Io", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]
else:
    import fcntl

DEVNULL = os.devnull  # "/dev/null" on POSIX, "nul" on Windows


@contextlib.contextmanager
def exclusive(fd):
    """Hold an exclusive, blocking lock on an open file descriptor for the duration of the block."""
    if not WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
        return  # closing the fd releases the lock
    os.lseek(fd, 0, os.SEEK_SET)
    while True:  # msvcrt.LK_LOCK gives up after ~10 s; lanes waits as long as flock would
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            break
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EDEADLK):  # held by someone else: wait; anything else: fail
                raise
            time.sleep(0.05)
    try:
        yield
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


def fchmod(fd, mode):
    if not WINDOWS:  # Windows has no POSIX modes; the file lives under the user's own profile
        os.fchmod(fd, mode)


# ---- processes ---------------------------------------------------------------------------------

_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_NO_WINDOW = 0x08000000
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _kill_on_close_job(proc, allow_breakaway=False):
    """Windows: put proc in a job object that dies with this process. If lanes is killed, Windows ends the
    agent and everything it started (POSIX gets that from the session plus the reaper's killpg). A process
    the agent starts in its first instant, before the assignment, can escape; node/agy start far slower."""
    job = _k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _EXTENDED()
    info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if allow_breakaway:  # JOB_OBJECT_LIMIT_BREAKAWAY_OK: a detached bg wrapper may leave with CREATE_BREAKAWAY_FROM_JOB
        info.Basic.LimitFlags |= 0x800
    if _k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)) \
            and _k32.AssignProcessToJobObject(job, int(proc._handle)):
        return job
    _k32.CloseHandle(job)
    return None


def popen_group(argv, detached=False, *, priority=None, **kw):
    """Popen in a new process group/session, so the terminal never signals it and kill_tree reaches
    all of it. `detached` outlives the calling console. `priority="below-normal"` lowers CPU priority."""
    if priority not in (None, "below-normal"):
        raise ValueError(f"unknown priority: {priority}")
    if not WINDOWS:
        if priority == "below-normal":
            preexec = kw.get("preexec_fn")

            def lower_priority():
                os.nice(10)
                if preexec is not None:
                    preexec()

            kw["preexec_fn"] = lower_priority
        return subprocess.Popen(argv, start_new_session=True, **kw)
    flags = _CREATE_NEW_PROCESS_GROUP | (_CREATE_NO_WINDOW if detached else 0)
    if priority == "below-normal":
        flags |= 0x4000  # BELOW_NORMAL_PRIORITY_CLASS
    if detached:
        try:  # leave the caller's job object, if it lets us, so closing that console does not kill the job
            return subprocess.Popen(argv, creationflags=flags | _CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:
            pass
        return subprocess.Popen(argv, creationflags=flags, **kw)
    p = subprocess.Popen(argv, creationflags=flags, **kw)
    p._lanes_job = _kill_on_close_job(p)
    return p


def attach_kill_on_close(proc):
    """Windows: tie proc's lifetime to ours (used by the UTF-8 re-exec in lanes.py, so killing the outer
    lanes also ends the inner one and, through its own job, the agent). The job allows breakaway, so a
    `run --bg` wrapper the inner starts can leave it and outlive the outer. POSIX: no-op."""
    if WINDOWS:
        proc._lanes_job = _kill_on_close_job(proc, allow_breakaway=True)


def wait(proc, timeout=None):
    """proc.wait(timeout) that Ctrl-C can interrupt. On Windows Popen.wait() is one WaitForSingleObject
    call, which a console Ctrl-C cannot break, so wait in short slices and let Python deliver the signal."""
    if not WINDOWS:
        return proc.wait(timeout)
    end = None if timeout is None else time.monotonic() + timeout
    while True:
        step = 0.25 if end is None else min(0.25, max(0.0, end - time.monotonic()))
        try:
            return proc.wait(step)
        except subprocess.TimeoutExpired:
            if end is not None and time.monotonic() >= end:
                raise subprocess.TimeoutExpired(proc.args, timeout)


def run_captured(argv, timeout, env=None, stdin=None):
    """subprocess.run(capture_output=True, text=True, errors="replace", timeout=...) whose timeout also ends
    the child's own children. POSIX: exactly subprocess.run. Windows: subprocess.run kills only the direct
    child and then waits, without a timeout, for the pipes that a grandchild (node codex.js -> codex.exe)
    still holds open, so the child runs in a kill-on-close job and the timeout ends the whole job."""
    if not WINDOWS:
        return subprocess.run(argv, capture_output=True, text=True, errors="replace",
                              timeout=timeout, env=env, stdin=stdin)
    p = popen_group(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                    env=env, stdin=stdin)
    end = None if timeout is None else time.monotonic() + timeout
    try:
        while True:  # short slices: a long communicate() is a thread join that Ctrl-C cannot break before 3.13
            step = 0.25 if end is None else min(0.25, max(0.0, end - time.monotonic()))
            try:
                out, err = p.communicate(timeout=step)
                break
            except subprocess.TimeoutExpired:
                if end is not None and time.monotonic() >= end:
                    raise
    except subprocess.TimeoutExpired:
        kill_tree(p.pid, p)
        out, err = p.communicate()
        raise subprocess.TimeoutExpired(argv, timeout, output=out, stderr=err)
    except BaseException:
        kill_tree(p.pid, p)
        p.wait()
        raise
    finally:
        close_job(p)
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def close_job(proc):
    """Windows: release proc's job handle once it is done with (closing it kills what is still in the job)."""
    job = getattr(proc, "_lanes_job", None)
    if WINDOWS and job:
        proc._lanes_job = None
        _k32.CloseHandle(job)


def reap_group(pgid):
    """Clean up after a background wrapper that died. POSIX: kill its agent's process group. Windows: nothing
    to do, the agent's job object died with the wrapper; killing by pid could hit a recycled pid."""
    if not WINDOWS:
        kill_tree(pgid)


def kill_tree(pid, proc=None):
    """Kill a process and everything it started. Never raises. Pass the Popen when there is one."""
    if WINDOWS and getattr(proc, "_lanes_job", None):
        if _k32.TerminateJobObject(proc._lanes_job, 1):
            return
    if not WINDOWS:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        return
    taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
    try:
        subprocess.run([taskkill, "/T", "/F", "/PID", str(int(pid))], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if proc is not None and proc.poll() is None:  # taskkill missing or refused: at least end the direct child
        try:
            proc.kill()
        except OSError:
            pass


def alive(pid):
    """True when a process with this pid exists. On Windows os.kill(pid, 0) would TERMINATE it."""
    if not WINDOWS:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        return True
    h = _k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5  # access denied: it exists; anything else: it does not
    try:
        code = wintypes.DWORD()
        if not _k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return True
        return code.value == 259  # STILL_ACTIVE
    finally:
        _k32.CloseHandle(h)


# npm/pnpm/yarn cmd-shim: the script it runs, `"%dp0%\<path>" %*` (npm 7+) or `"%~dp0\<path>" %*` (older)
_SHIM_TARGET = re.compile(r'"%~?dp0%?\\([^"]+)"\s*%\*', re.I)
_SHIM_NODE = re.compile(r'_prog=node"|\\node\.exe"|^\s*(?:@?"?node"?)\s+"%~?dp0', re.I | re.M)
_BATCH = (".cmd", ".bat")
_CMD_META = re.compile(r'[&|<>^%!"\r\n]')  # characters cmd.exe acts on in a batch file's arguments


def which(name):
    """shutil.which, but on Windows only a file with a PATHEXT extension counts. Python 3.12.0 returned
    npm's extensionless sh shim (`codex`) ahead of `codex.cmd`, and CreateProcess cannot run that."""
    exe = shutil.which(name)
    if not WINDOWS or exe is None or Path(name).suffix:
        return exe
    exts = [e.lower() for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
    if Path(exe).suffix.lower() in exts:
        return exe
    for e in exts:
        found = shutil.which(name + e)
        if found:
            return found
    return None


def _npm_target(cmd_file):
    """The argv prefix an npm-style .cmd shim stands for: (node, script) for a Node script, (exe,) for a
    native .exe target (packages that ship a binary), else None."""
    try:
        text = Path(cmd_file).read_text(errors="replace")
    except OSError:
        return None
    m = _SHIM_TARGET.search(text)
    if not m:
        return None
    d = Path(cmd_file).parent
    script = (d / m.group(1).lstrip("\\/")).resolve()  # `%~dp0` ends in `\`: never let the rest start at the root
    if script.suffix.lower() == ".exe" and script.name.lower() != "node.exe" and script.is_file():
        return (str(script),)
    if not _SHIM_NODE.search(text):
        return None
    # node options cmd-shim copies from the script's shebang sit between node and the script: keep them
    line = text[text.rfind("\n", 0, m.start()) + 1:m.start()]
    k = max(line.rfind('"%_prog%"'), line.lower().rfind('node.exe"'), line.lower().rfind("node "))
    flags = line[k:].split()[1:] if k >= 0 else []
    if any(not f.startswith("-") for f in flags):
        return None  # something we do not understand runs there: leave the shim alone
    node = d / "node.exe" if (d / "node.exe").is_file() else which("node")
    if node and script.is_file() and script.name.lower() != "node.exe":
        return (str(node), *flags, str(script))
    return None


def resolve_argv(argv):
    """argv with argv[0] made directly executable. POSIX: unchanged. Windows: CreateProcess finds only
    .exe files, and a .cmd/.bat would re-parse every argument through cmd.exe (a prompt with quotes or
    newlines breaks), so an npm shim (codex.cmd) runs as `node <its script>` instead. Any other batch file
    comes back as it is: fine for fixed flags (--version, --help), never for a prompt (see launcher_problem)."""
    if not WINDOWS or not argv:
        return list(argv)
    exe = which(argv[0])
    if exe is None:
        return list(argv)  # Popen raises; callers map that to "missing binary"
    if Path(exe).suffix.lower() in _BATCH:
        nt = _npm_target(exe)
        if nt:
            return list(nt) + list(argv[1:])
    return [exe] + list(argv[1:])


def launcher_problem(argv, has_prompt=True):
    """Windows: why argv must not run with a prompt in it, or None. A batch file that is not an npm Node
    shim would hand every argument to cmd.exe: the prompt would stop at its first newline, `&`, `|`, `%`
    and quotes would be interpreted (a prompt could run commands), and cmd.exe caps the line near 8191.
    has_prompt=False (the prompt goes on stdin) allows a batch file only when no argument holds a character
    cmd.exe acts on (a model name or path could still carry one)."""
    if not WINDOWS or not argv:
        return None
    r = resolve_argv(argv)
    if Path(r[0]).suffix.lower() in _BATCH and (has_prompt or any(_CMD_META.search(str(x)) for x in r[1:])):
        return (f"{argv[0]} is a batch-file wrapper ({Path(r[0]).name}) that lanes cannot pass a prompt "
                "through safely on Windows; install that CLI as an .exe or an npm package")
    limit = 8191 if Path(r[0]).suffix.lower() in _BATCH else CMDLINE_MAX  # cmd.exe's own line limit
    if len(subprocess.list2cmdline(r).encode("utf-16-le")) // 2 >= limit:  # the limit counts UTF-16 units
        return (f"prompt too long for a Windows command line ({limit} characters) with {argv[0]}: "
                "shorten the brief, or use a CLI that reads it on stdin (claude)")
    return None


CMDLINE_MAX = 32767  # CreateProcess limit, including the program path


# ---- files -------------------------------------------------------------------------------------

def _retry(fn, *a):
    """Windows: os.replace and reads fail with PermissionError while another process (a `lanes wait` poller,
    an antivirus scan) has the file open, since Python opens files without FILE_SHARE_DELETE. Retry ~2 s."""
    if not WINDOWS:
        return fn(*a)
    for i in range(40):
        try:
            return fn(*a)
        except PermissionError:
            if i == 39:
                raise
            time.sleep(0.05)


def read_prompt(path):
    """A prompt file's text. POSIX: as before. Windows: PowerShell 5 writes UTF-16 (`>`) or the ANSI code page
    (Set-Content) and Notepad may add a BOM, so decode by BOM, then UTF-8, then the ANSI code page. Line ends
    become \n, as text-mode reading gives on POSIX (lanes writes the prompt back in text mode: \r\r\n otherwise)."""
    if not WINDOWS:
        return Path(path).read_text()
    b = Path(path).read_bytes()
    if b[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        text = b.decode("utf-32", errors="replace")
    elif b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = b.decode("utf-16", errors="replace")
    else:
        try:
            text = b.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = b.decode(f"cp{ctypes.windll.kernel32.GetACP()}", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def replace(src, dst):
    _retry(os.replace, src, dst)


def read_text(path):
    return _retry(Path(path).read_text)


# ---- install links -----------------------------------------------------------------------------

def is_link(p: Path):
    """A symlink, or on Windows a directory junction (what install makes there)."""
    if p.is_symlink():
        return True
    if not WINDOWS:
        return False
    if hasattr(os.path, "isjunction"):  # 3.12+
        return os.path.isjunction(str(p))
    try:  # 3.9-3.11: a junction is a mount-point reparse point
        return os.lstat(str(p)).st_reparse_tag == 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
    except (OSError, AttributeError):
        return False


def link_target(p: Path):
    return Path(os.path.realpath(str(p)))


def remove_link(p: Path):
    if WINDOWS and is_link(p) and not p.is_symlink():  # is_link, not is_dir: a dangling junction too
        os.rmdir(str(p))  # removes the junction itself, never what it points at
    else:
        p.unlink()


def make_dir_link(target: Path, src: Path):
    """Link a directory. Windows: a junction, which needs neither admin rights nor Developer Mode."""
    if not WINDOWS:
        target.symlink_to(src)
        return
    try:
        import _winapi
        _winapi.CreateJunction(str(src), str(target))
        return
    except (ImportError, AttributeError, OSError):
        pass
    # one string, each path in quotes, so cmd.exe reads `&` or `^` in a path literally (`"` cannot occur in one)
    r = subprocess.run(f'cmd /d /c mklink /J "{target}" "{src}"',
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode or not is_link(target):  # e.g. a network share or a non-NTFS volume
        raise OSError(f"cannot create a junction at {target}")
