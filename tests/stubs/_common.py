"""Shared helpers for the CLI stubs; behaviour is chosen by env STUB_MODE (comma list)."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EMAIL = "someone@example.org"


NAME = ""


def log(name):
    global NAME
    NAME = name
    p = os.environ.get("STUB_LOG")
    if p:
        line = (json.dumps([name] + sys.argv[1:]) + "\n").encode()
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0))
        try:
            if os.name == "nt":  # Windows O_APPEND is seek+write: parallel stubs would overwrite each other
                import msvcrt
                import time
                while True:
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as e:
                        if e.errno not in (13, 36):  # EACCES, EDEADLOCK: held by another stub
                            raise
                        time.sleep(0.01)
                os.lseek(fd, 0, os.SEEK_END)
                os.write(fd, line)
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                os.write(fd, line)
        finally:
            os.close(fd)


def has(flag):
    return flag in os.environ.get("STUB_MODE", "").split(",")


def fixture(name):
    return (ROOT / "tests" / "fixtures" / name).read_text()


def show_help(key):
    if has("nohelp"):
        print("usage: stub [options]")
        return
    flags = json.load(open(ROOT / "adapters.json"))[key]["required_flags"]
    print("Options:\n" + "\n".join("  " + f for f in flags))


def model_call(out_path=None):
    """Pretend to send the probe prompt (or a runner job) to a model."""
    if has("limit"):  # print this CLI's first limit pattern, like a real plan error
        key = {"cursor-agent": "cursor"}.get(NAME, NAME)
        sys.stderr.write(json.load(open(ROOT / "adapters.json"))[key]["limit_error_patterns"][0] + "\n")
        sys.exit(1)
    if has("denied"):  # agy headless: tool calls refused, empty answer, exit 0
        print(json.dumps({"status": "SUCCESS", "response": "", "result": "",
                          "denied_actions": [{"action": "read_file", "target": "/secret/path"}]}))
        return
    if has("empty"):
        print(json.dumps({"status": "SUCCESS", "response": "", "result": ""}))
        return
    if has("denied_answer"):  # an answer, but something was refused on the way
        print(json.dumps({"response": "partial answer", "result": "partial answer",
                          "denied_actions": [{"action": "command", "display_name": "Bash"}]}))
        return
    if has("writefail"):  # edits, then dies: the job is partial work, not a clean failure
        Path("stub_output.txt").write_text("partial")
        sys.stderr.write("Error: something broke\n")
        sys.exit(1)
    if has("breakgit"):  # the worktree stops being a git checkout while the agent runs
        os.remove(".git")
    if has("write") or has("write2"):
        Path("stub_output.txt").write_text("changed again" if has("write2") else "changed")
    if has("write") or has("write2") or has("nowrite") or has("json"):
        if out_path:
            Path(out_path).write_text("ANSWER")
        print(json.dumps({"result": "ANSWER", "response": "ANSWER"}) if has("json") else "done")
        return
    if has("ok"):
        if out_path:
            Path(out_path).write_text("OK")
        print("OK")
        return
    sys.stderr.write("Error: code=QUOTA_EXHAUSTED rate_limit_reached usage_limit_reached\n" if has("plan_error")
                     else "Error: something broke\n")
    sys.exit(1)
