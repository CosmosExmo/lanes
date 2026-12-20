"""Test helpers that make the suite run on POSIX and Windows alike.

POSIX: the stub CLIs in tests/stubs are executable scripts with a shebang, used as they are.
Windows: CreateProcess runs only real executables, so each stub gets an .exe launcher (pip's vendored distlib,
the same launchers pip writes for console scripts) that runs it with this interpreter.
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STUB_SRC = ROOT / "tests" / "stubs"
WINDOWS = os.name == "nt"
_built = None


def _launcher(target_dir: Path, name: str, script: Path):
    try:
        from pip._vendor.distlib.scripts import ScriptMaker  # pip ships with most CPython installs
    except ImportError as e:  # uv-managed or embeddable Pythons have no pip
        import unittest
        raise unittest.SkipTest("Windows stub CLIs need pip (pip._vendor.distlib)") from e
    maker = ScriptMaker(str(script.parent), str(target_dir), add_launchers=True)
    maker.executable = sys.executable
    maker.variants = {""}
    maker.clobber = True
    made = maker.make(script.name)
    exe = target_dir / (script.name + ".exe")
    if script.name != name:
        os.replace(exe, target_dir / (name + ".exe"))
    for f in made:  # keep only the .exe
        if not f.endswith(".exe") and os.path.exists(f):
            os.remove(f)


def stubs_dir() -> Path:
    """Directory to put first on PATH so the stub CLIs run instead of real ones."""
    global _built
    if not WINDOWS:
        return STUB_SRC
    if _built is None:
        d = Path(tempfile.mkdtemp(prefix="lanes-stubs-"))
        atexit.register(shutil.rmtree, d, True)
        for f in STUB_SRC.iterdir():
            if f.is_file() and not f.name.startswith("_") and f.suffix == "":
                _launcher(d, f.name, f)
        _built = d
        # the launcher runs the script from inside the .exe, so `from _common import *` needs the real dir
        os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(STUB_SRC), os.environ.get("PYTHONPATH")]))
    return _built


def make_stub(bin_dir: Path, name: str, sh: str, py: str):
    """A one-off stub CLI `name` in bin_dir: the shell script `sh` on POSIX (as the suite always used),
    the same behaviour as Python `py` on Windows."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if not WINDOWS:
        p = bin_dir / name
        p.write_text(sh)
        p.chmod(0o755)
        return
    code = py
    src = Path(tempfile.mkdtemp(prefix="lanes-src-"))
    atexit.register(shutil.rmtree, src, True)
    (src / name).write_text("#!/usr/bin/env python3\n" + code + "\n")  # distlib adds a launcher only with one
    _launcher(bin_dir, name, src / name)


def home_env(home) -> dict:
    """Point the home directory at `home`: POSIX reads HOME, Windows reads USERPROFILE."""
    return {"HOME": str(home), "USERPROFILE": str(home)}


def base_env() -> dict:
    """What a child Python needs from the environment beyond the keys a test sets itself. POSIX: nothing.
    Windows: SYSTEMROOT and friends (without them Python cannot even start its RNG) and the stub PYTHONPATH."""
    if not WINDOWS:
        return {}
    keep = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "TEMP", "TMP", "PATHEXT", "COMSPEC", "PYTHONPATH")
    return {k: os.environ[k] for k in keep if k in os.environ}


def zone(name: str):
    """ZoneInfo(name), or a fixed-offset stand-in when the tz database is missing (Windows without the tzdata
    package). The stand-ins cover the zones the tests use; both have had no DST since 2016."""
    from datetime import timedelta, timezone
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        fixed = {"UTC": timezone.utc, "Europe/Istanbul": timezone(timedelta(hours=3), "Europe/Istanbul")}
        if name in fixed:
            return fixed[name]
        raise


def has_tzdata() -> bool:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("Europe/Istanbul")
        return True
    except Exception:
        return False
