"""Runner: execute one lane headless (read-only, or writing in an isolated git worktree), in the
foreground or background, record a ledger row with measured quota deltas, and mark a pool exhausted
on a limit error. Stdlib only.

Job output files (prompt/argv/stdout/stderr/out/meta) are raw local work product, mode 0600; only
the ledger and lanes' own printed diagnostics are redacted.
"""
import contextlib
import hashlib
import json
import ntpath
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import compat, discover, pick, procs, results, state, worktrees
from .quota import Window, effective_used

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = Path(__file__).resolve().parents[1]
_HEAD = "You are a worker started by `lanes`. Do not delegate, spawn agents or call other agent CLIs. "
_TAIL = " You may read any file or directory the task names, wherever it is. Finish with a short result summary."
PREAMBLE = _HEAD + "Write only inside the current directory." + _TAIL
NO_COMMIT = (" Leave your changes uncommitted: do not run git commit, git add or git stash (the git metadata is outside"
             " your sandbox; lanes or the lead commits from your diff).")
NO_RG = " `rg` is not installed here; use %s."
POLL = 2
QUOTA_READERS = ("claude_usage", "codex_rpc", "agy_usage")
_JID = re.compile(r"^[\w-]+$")
_AUTH = re.compile(r"not logged in|unauthori[sz]ed|authentication (?:failed|required)|invalid api key|"
                   r"log ?in required|please log ?in|\b401\b", re.I)


def load_adapters():
    return json.loads((ROOT / "adapters.json").read_text())


def preamble(write_dirs=(), write=False):
    """PREAMBLE, plus a hint when ripgrep is missing (workers that call `rg` lose turns to the failure).
    The write sentence names the effective writable roots: the current directory and the --add-dir paths passed.
    Write jobs are told not to commit: codex cannot write the worktree's git dir, and every failed attempt costs
    the worker turns (and lanes now commits for it with --commit)."""
    text = PREAMBLE
    if write_dirs:
        text = (_HEAD + "Write only inside the current directory and these directories: " + "; ".join(write_dirs)
                + "." + _TAIL)
    if write:
        text += NO_COMMIT
    if compat.which("rg"):
        return text
    return text + NO_RG % ("Select-String, findstr or git grep" if compat.WINDOWS else "grep or git grep")


def _die(code, msg):
    sys.stderr.write(state.redact(msg) + "\n")
    raise SystemExit(code)


def _jid(x):
    if not isinstance(x, str) or not _JID.match(x):
        _die(2, "bad job id")
    return x


def _jobs():
    return state.CACHE_DIR() / "jobs"


def _put(path, text=""):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return path


def _save_meta(m):
    d = _jobs() / m["job"]
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".meta-")  # 0600, replaced atomically for wait/overlap readers
    with os.fdopen(fd, "w") as f:
        json.dump(m, f)
    compat.replace(tmp, d / "meta.json")


def _load_meta(job_id):
    try:
        return json.loads(compat.read_text(_jobs() / job_id / "meta.json"))
    except (OSError, ValueError):
        return None


# ---- argv / env / classification -------------------------------------------------------------

def child_env(adapter, mode):
    """discover.child_env (keys stripped, adapter env and per-mode env applied) plus LANES_DEPTH=1."""
    return {**discover.child_env(adapter, mode), "LANES_DEPTH": "1"}


def _drive_relative(path):
    """Windows: "D:build" (drive, no root) and "\\foo" (root, no drive) mean different things per process state."""
    drive, rest = ntpath.splitdrive(path)
    return bool(drive and not rest.startswith(("\\", "/"))) or bool(not drive and path.startswith(("\\", "/")))


def add_dir_argv(adapter, mode, dirs):
    """The CLI's own "also allow this directory" flag, once per directory, or [] when it has none for this mode."""
    spec = adapter.get("add_dir")
    if not spec or mode not in spec["modes"]:
        return []
    return [x for d in dirs for x in (spec["flag"], str(d))]


_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_START = r"(?:[A-Za-z]:[\\/]|\\\\[^\s\\/\"'`]+\\[^\s\\/\"'`]|/[\w.-]+/)"  # drive, UNC, POSIX with 2+ segments
_QUOTED = re.compile(r"([\"'`])(" + _START + r"[^\"'`\n]*)\1")
_BARE = re.compile(r"(?<![\w:/.\\<>])" + _START + r"[^\s\"'`<>|,;()\[\]]*")


def _norm(path):
    """(is_windows_style, normalized) with `..` collapsed; Windows-style paths compare case-insensitively."""
    if re.match(r"[A-Za-z]:|\\\\", path) or "\\" in path:
        return True, ntpath.normpath(path).lower()
    return False, posixpath.normpath(path)


def _inside(path, roots):
    win, p = _norm(path)
    for r in roots:
        rwin, rp = _norm(str(r))
        sep = "\\" if win else "/"
        if win == rwin and (p == rp or p.startswith(rp.rstrip(sep) + sep)):
            return True
    return False


def outside_paths(text, roots):
    """Absolute paths a prompt names (drive, UNC, POSIX with two or more segments; quoted paths may hold spaces;
    URLs are skipped) that are not inside any of `roots`, to warn that a CLI will not read them."""
    text = _URL.sub(" ", text)
    for r in roots:  # a root with a space in it must not be cut at the space and flagged
        text = re.sub(re.escape(str(r)) + r"(?![\\/]\.\.)", "<ROOT>", text, flags=re.I)
    found = []

    def add(raw):
        p = raw.rstrip(".:")
        # roots come resolved, a prompt may name the same place through a symlink (macOS: /tmp, /var)
        real = os.path.realpath(p) if p.startswith("/") and not compat.WINDOWS else p
        if p not in found and not _inside(p, roots) and not _inside(real, roots):
            found.append(p)
    for m in _QUOTED.finditer(text):
        add(m.group(2))
    for m in _BARE.finditer(_QUOTED.sub(" ", text)):
        add(m.group(0))
    return found


def build_argv(adapter, lane, mode, prompt_path, out_path, timeout_s, cwd="", add_dirs=()):
    """-> (argv, stdin path). prompt_path holds PREAMBLE + the user's prompt. The adapter's
    nesting_guard is appended for every mode; stdin is the prompt file for `stdin: prompt`, else /dev/null."""
    run = adapter["run"]
    tpl = run.get(mode) or (run["write"] if mode == "write_shell" else None)  # write already allows shell there
    if tpl is None:
        _die(2, f"{lane['cli']} has no {mode} mode")
    argv = discover.fill_template(
        discover.without_effort(adapter, lane["model"], lane.get("effort") or "", tpl), provider=lane.get("provider") or "", model=lane["model"], effort=lane.get("effort") or "",
        prompt=Path(prompt_path).read_text(), prompt_file=str(prompt_path), out=str(out_path),
        timeout=str(timeout_s), cwd=json.dumps(str(cwd))[1:-1])  # {cwd} sits inside a JSON string (agy --settings)
    argv += add_dir_argv(adapter, mode, add_dirs)
    argv += adapter.get("nesting_guard", [])
    problem = compat.launcher_problem(argv, has_prompt="{prompt}" in json.dumps(tpl))
    if problem:
        _die(2, problem)
    return argv, (str(prompt_path) if adapter["stdin"] == "prompt" else compat.DEVNULL)


def classify_failure(adapter, rc, stdout, stderr):
    """limit | auth | error | None. A zero exit is never a failure (answer text may quote error strings)."""
    if rc == 0:
        return None
    text = stdout + "\n" + stderr
    if discover.is_limit_error(adapter, text):
        return "limit"
    return "auth" if _AUTH.search(text) else "error"


# ---- quota, ledger, exhaustion -----------------------------------------------------------------

def _soonest_reset(pool, now):
    fut = [w["resets_at"] for w in pool.get("windows", []) if w["resets_at"] > now]
    return min(fut) if fut else 0


def _mark_exhausted(pool_id):
    with state.inventory_lock():
        inv = state.read_inventory(None)
        p = ((inv or {}).get("pools") or {}).get(pool_id)
        if p is None:
            return
        now = time.time()
        p["status"], p["exhausted_until"] = "exhausted", _soonest_reset(p, now) or now + 3600
        state.write_inventory(inv)


def _read_quota(m, adapters, cfg):
    """Windows for the job's pool when its official CLI has a quota reader, else None."""
    pool = ((state.read_inventory(None) or {}).get("pools") or {}).get(m["pool"]) or {}
    if adapters.get(pool.get("cli"), {}).get("quota") not in QUOTA_READERS:
        return None
    return discover.read_pool_windows(m["pool"], adapters, cfg, time.time())


def _alive(pid):
    return compat.alive(pid)


def _overlapped(m, t1):
    """True when another job on the same pool ran at any time during this one."""
    for d in _jobs().glob("*/meta.json"):
        try:
            o = json.loads(compat.read_text(d))
        except (OSError, ValueError):
            continue
        if o.get("job") == m["job"] or o.get("pool") != m["pool"] or o.get("started", 0) > t1:
            continue
        if o.get("status") == "running":
            if _alive(o.get("pid") or os.getpid()):
                return True
        elif o.get("finished", 0) > m["started"]:
            return True
    return False


def _base(m):
    return re.sub(r"-(low|medium|high|xhigh)$", "", m)  # an effort suffix is not part of the model


def _in_access(pool, lane):
    """True when (cli, provider[, model]) is an access entry the discovery recorded for the pool."""
    for x in pool.get("access") or []:
        if x["cli"] == lane["cli"] and (x.get("provider") or None) == (lane.get("provider") or None) \
                and (not x.get("models") or _base(lane["model"]) in {_base(m) for m in x["models"]}):
            return True
    return False


def _busy_cost(pool_id, me):
    """Sum of recorded est_cost per window over the OTHER live jobs on this pool."""
    busy = {}
    for f in _jobs().glob("*/meta.json"):
        try:
            o = json.loads(compat.read_text(f))
        except (OSError, ValueError):
            continue
        if o.get("job") == me or o.get("pool") != pool_id or o.get("status") != "running" \
                or not _alive(o.get("pid") or os.getpid()):
            continue
        for k, v in (o.get("est_cost") or {}).items():
            busy[k] = busy.get(k, 0) + v
    return busy


def _delta(before, after):
    b = {w.name: w.used_pct for w in before}
    d = {w.name: round(w.used_pct - b[w.name], 2) for w in after if w.name in b and w.used_pct >= b[w.name]}
    return d or None  # a window that reset in between has no measurable delta


def _finish(m, status, rc, delta=None, failure=None):
    now = time.time()
    m.update(status=status, rc=rc, finished=now, duration_s=round(now - m["started"], 1))
    if failure:
        m["failure"] = failure
    row = {k: m.get(k) for k in ("job", "pool", "cli", "model", "effort", "tier", "kind", "task", "mode",
                                 "duration_s", "rc", "status", "worktree")}
    if row["worktree"]:  # relative to the cache: no home path in the ledger
        row["worktree"] = Path(os.path.relpath(row["worktree"], state.CACHE_DIR())).as_posix()
    if delta:
        row["delta"] = delta
    state.append_ledger({**row, "outcome": None})  # ledger first: a finished meta implies a ledger row
    _save_meta(m)


# ---- execution ---------------------------------------------------------------------------------

class GitFailed(RuntimeError):
    pass


def _snapshot(wt, gitdir=None, untrusted=()):
    """Fingerprint of a worktree: HEAD, status, tracked diff and the content of untracked files
    (`git diff HEAD` ignores those, and a resumed job usually edits what job 1 created). Runs after the worker,
    outside its sandbox, so git goes through worktrees.run: the admin dir recorded before the worker started is
    pinned (a worker can rewrite `<wt>/.git`), hooks, fsmonitor, external diff and textconv are off."""
    def g(*a):
        try:
            r = worktrees.run(wt, *a, gitdir=gitdir, untrusted=untrusted)
        except OSError as e:  # the worktree's git dir could not be verified
            raise GitFailed("git status failed") from e
        if r.returncode:  # an unreadable worktree must never look like "nothing changed"
            raise GitFailed("git status failed")
        return r.stdout
    h = hashlib.sha1()
    for part in (g("rev-parse", "HEAD"), g("status", "--porcelain"),
                 g("diff", "HEAD", "--no-ext-diff", "--no-textconv")):
        h.update(part.encode(errors="replace") + b"\0")
    for name in sorted(g("ls-files", "-o", "--exclude-standard", "-z").split("\0")):
        f = Path(wt) / name
        try:
            data = os.readlink(f).encode() if f.is_symlink() else f.read_bytes() if f.is_file() else b""
        except OSError:
            data = b""
        h.update(name.encode(errors="replace") + b"\0" + data + b"\0")
    return h.hexdigest()


def _kill(p):
    compat.kill_tree(p.pid, p)  # the child runs in its own session/group; the terminal never signals it
    p.wait()


def _on_term(*_):
    raise KeyboardInterrupt


def _spawn(spec, m, env, timeout_s):
    jd = _jobs() / m["job"]
    m.pop("state_error", None)  # belongs to one attempt; an effort retry starts clean
    fds = [os.open(jd / n, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600) for n in ("stdout.txt", "stderr.txt")]
    try:
        old = signal.signal(signal.SIGTERM, _on_term)  # SIGTERM to lanes behaves like Ctrl-C
    except ValueError:  # not the main thread
        old = None
    env = {**env, "PWD": str(m["cwd"])}  # Popen(cwd=) leaves $PWD at the caller's dir; opencode trusts $PWD
    try:
        with open(spec["stdin"], "rb") as stdin:
            p = compat.popen_group(compat.resolve_argv(spec["argv"]), cwd=m["cwd"], env=env, stdin=stdin,
                                   stdout=fds[0], stderr=fds[1], priority=m.get("priority"))
            try:
                if m.get("status") == "running":  # a dead wrapper's reaper needs this to find the agent
                    m["pgid"] = p.pid
                    try:
                        _save_meta(m)
                        _put(jd / "pid", str(p.pid))  # `lanes ps`/`pause` and outside tools find the CLI's tree here
                    except OSError:  # without the record nobody could pause or reap it: stop it now
                        _kill(p)
                        m["state_error"] = True
                        return 125
                return _wait_unpaused(p, jd, timeout_s)  # Ctrl-C must reach us while we wait
            except subprocess.TimeoutExpired:
                _kill(p)
                return 124
            except BaseException:  # Ctrl-C / SIGTERM / a meta write that failed: never leave a CLI running
                _kill(p)
                raise
            finally:
                # Windows: closing the kill-on-close job ends what the CLI left running. POSIX gets no equivalent
                # here: once the CLI is reaped its group id can be reused, and killpg would then hit a stranger
                # (seen under WSL: it killed the clock sync and wall time jumped by ~75 s).
                compat.close_job(p)
                if m.get("pgid") == p.pid:  # the CLI is gone: its pid may be reused, so pause must not find it
                    m["pgid"] = None
                    with contextlib.suppress(OSError):
                        _save_meta(m)
    except OSError:
        return 127  # binary missing / cwd gone
    finally:
        if old is not None:
            signal.signal(signal.SIGTERM, old)
        for fd in fds:
            os.close(fd)


def _wait_unpaused(p, jd, timeout_s):
    """compat.wait with a deadline that stops while `lanes pause` holds the job: paused time is not run time."""
    t0 = time.monotonic()  # never the wall clock: it can jump (WSL resyncs it by over a minute at a time)
    while True:
        left = t0 + timeout_s + procs.paused_seconds(jd) - time.monotonic()
        if left <= 0 and not procs.is_paused(jd):
            raise subprocess.TimeoutExpired(p.args, timeout_s)
        try:
            return compat.wait(p, min(POLL, max(left, 0.25)))
        except subprocess.TimeoutExpired:
            continue


def _write_answer(adapter, mode, jd, stdout):
    """out.txt = the CLI's own {out} file when it wrote one, else the adapter's answer_field from
    stdout JSON, else raw stdout."""
    out = jd / "out.txt"
    tpl = adapter["run"].get(mode) or adapter["run"]["write"]
    if any("{out}" in t for t in tpl) and out.exists() and out.stat().st_size:
        return out.read_text()
    text, field = stdout, adapter.get("answer_field")
    if field:
        try:
            v = json.loads(stdout)[field]
            text = v if isinstance(v, str) else stdout
        except (ValueError, KeyError, TypeError):
            pass
    _put(out, text)
    return text


def _denied(stdout):
    """Names (never targets) of the tool actions a headless CLI refused, from its JSON `denied_actions`."""
    try:
        acts = json.loads(stdout)["denied_actions"]
        return sorted({a["action"] for a in acts if isinstance(a, dict) and isinstance(a.get("action"), str)})
    except (ValueError, KeyError, TypeError):
        return []


def _streams(jd):
    return tuple((jd / n).read_text(errors="replace") for n in ("stdout.txt", "stderr.txt"))


def _retry_without_effort(m, a, jd):
    """The CLI refused the effort flag for this model (agy: "--effort is not supported for model"): run once more
    without it. Only when the refusal ended the run before it changed anything."""
    if m.get("effort") in ("", "default", None) or m.get("effort_retried"):
        return None
    if m["worktree"] and _wt_snapshot(m) != m["snap"]:
        return None
    procs.clear_stale(jd)  # a pause taken between the two runs would otherwise stop the new run's clock
    lane = {k: m.get(k) for k in ("pool", "cli", "provider", "model")}
    lane["effort"] = "default"  # discover.without_effort drops the flag for "default"
    argv, stdin = build_argv(a, lane, m["mode"], jd / "prompt.txt", jd / "out.txt", m["timeout_s"], m["cwd"],
                             m.get("add_dirs") or [])
    _put(jd / "argv.json", json.dumps({"argv": argv, "stdin": stdin}))
    m["effort_retried"], m["effort_requested"], m["effort"] = True, m["effort"], ""
    _put(jd / "out.txt")
    return _spawn({"argv": argv, "stdin": stdin}, m, child_env(a, "read" if m["mode"] == "read" else "write"),
                  m["timeout_s"])


def _wt_snapshot(m):
    return _snapshot(m["worktree"], m.get("gitdir"), m.get("add_dirs") or ())


def _git_link_intact(m):
    """True when <wt>/.git still leads to the admin dir recorded before the worker ran."""
    try:
        return Path(worktrees.admin_dir(m["worktree"], untrusted=m.get("add_dirs") or ())) == Path(m["gitdir"])
    except OSError:
        return False


def _cli_error(a, rc, answer, stdout, stderr):
    """Text to match the CLI's own error patterns against, or "" when the run produced an answer and exited 0:
    a worker that reads or reviews lanes itself quotes those patterns in its answer."""
    real = answer.strip() and not (a.get("answer_field") and answer == stdout)  # raw-stdout fallback: no answer
    if rc == 0 and real:
        return ""
    return stderr + "\n" + stdout  # agy puts its error in stdout's JSON


def _commit_message(m, answer):
    """--commit-message, else the answer's first prose line (markdown marks stripped, <= 72 chars)."""
    if isinstance(m.get("commit"), str) and m["commit"].strip():
        return m["commit"].strip()
    fence = False
    for line in answer.splitlines():
        if line.lstrip().startswith(("```", "~~~")):  # skip code blocks (an OUTPUT json block, a diff)
            fence = not fence
            continue
        t = "" if fence else re.sub(r"^[#>*\-\s`]+|[*`]+", "", line).strip()
        if len(t) > 3:
            subject = t if len(t) <= 72 else t[:69].rstrip() + "..."
            break
    else:
        subject = f"lanes {m['job']}"
    return f"{subject}\n\nlanes job {m['job']} ({m['pool']} {m['cli']} {m['model']} {m.get('effort') or ''})".rstrip()


def _execute(m):
    jd, adapters, cfg = _jobs() / m["job"], load_adapters(), state.load_config()
    a, spec = adapters[m["cli"]], json.loads((_jobs() / m["job"] / "argv.json").read_text())
    before = _read_quota(m, adapters, cfg)
    if m.get("audit"):
        from .audit import still_enabled
        if not still_enabled(m["audit"], m["cli"]):
            _finish(m, "failed", None, failure="audit disabled or interrupted")
            return
    rc = _spawn(spec, m, child_env(a, "read" if m["mode"] == "read" else "write"), m["timeout_s"])
    notes = []
    stdout, stderr = _streams(jd)
    answer = _write_answer(a, m["mode"], jd, stdout)
    if not m.get("audit") and results.rejected_effort(a, _cli_error(a, rc, answer, stdout, stderr)):
        try:
            rc2 = _retry_without_effort(m, a, jd)
        except GitFailed:
            rc2 = None
        if rc2 is not None:
            rc = rc2
            notes.append(f"{m['model']} rejected --effort {m['effort_requested']}; ran without it")
            stdout, stderr = _streams(jd)
            answer = _write_answer(a, m["mode"], jd, stdout)
    procs.clear_stale(jd)
    t1 = time.time()
    after = _read_quota(m, adapters, cfg) if before else None
    delta = _delta(before, after) if before and after and not _overlapped(m, t1) else None
    data = results.structured_answer(answer)
    if data is not None:  # the brief's OUTPUT block, for `lanes wait --field`
        _put(jd / "answer.json", json.dumps(data, indent=1))
    fail = classify_failure(a, rc, stdout, stderr)
    denied = _denied(stdout)  # agy lists only the asks it auto-denied, and each one ended the turn there
    if denied:
        notes.append("tools denied: " + ", ".join(denied))
    refused = results.sandbox_denials(a, stderr)  # codex exec rejects every approval request it would need
    if refused:
        notes.append(f"sandbox refused {refused} command(s); check the answer says the task was done")
    missing = results.model_missing(a, _cli_error(a, rc, answer, stdout, stderr))
    if missing:
        notes.append(f"{m['model']} is not available to {m['cli']}; run `lanes discover --refresh`")
    empty = bool(a.get("answer_field")) and not answer.strip()  # exit 0 without an answer is not a success
    if empty:
        notes.append("empty answer")
    # agy ends its turn at the first denied tool, so its answer is cut short. codex goes on after a refused command
    # and usually finds another way (in 119 real write jobs, 44 had refusals, mostly `cargo test` asking to write
    # outside the sandbox), so for codex a refusal is a warning on the status line, not a verdict.
    cut = bool(denied)
    if m["worktree"] and m.get("gitdir") and not _git_link_intact(m):  # before any other verdict, limit included
        notes.append("the worker changed or removed the worktree's .git; review it by hand before using it")
        m["note"] = "; ".join(notes)
        _finish(m, "failed", rc, delta, "git status failed")
        return
    if fail == "limit":
        status = "limit"
        _mark_exhausted(m["pool"])
    elif missing:  # without this it reads as a generic failure (codex: exit 1) or an empty answer
        status, fail = "failed", "model not found"
    elif m["worktree"]:  # a write job is judged by what changed in its worktree, not by the exit code
        try:
            changed = _wt_snapshot(m) != m["snap"]
        except GitFailed as e:
            _finish(m, "failed", rc, delta, str(e))
            return
        if changed:
            status = "done" if rc == 0 and not cut else "partial"
        elif rc == 0 and not cut:
            status = "no_changes"
        else:
            status, fail = "failed", fail or "cut short: tools denied"
    elif (empty or cut) and rc == 0:  # a write job with a worktree is judged by its diff instead (above)
        status, fail = "failed", "empty answer" if empty else "cut short: tools denied"
    else:
        status = "done" if rc == 0 else "failed"
    if m.pop("state_error", None):
        status, fail = "failed", "could not record the job's state (disk full or meta.json locked)"
    reason = (fail if status == "failed" and fail and fail.startswith("could not record") else
              results.failure_reason(rc, m["timeout_s"], procs.paused_seconds(jd)) if rc else None)
    if reason:
        m["reason"] = reason
    elif status == "partial" and cut:
        m["reason"] = "the sandbox refused commands"
    if m["worktree"] and m.get("commit") and status == "done":
        r = worktrees.commit(m["worktree"], _commit_message(m, answer), gitdir=m.get("gitdir"),
                             untrusted=m.get("add_dirs") or ())
        m["committed"] = r.get("committed")
        if r.get("error"):  # the work is there but not committed: the lead must look, so not `done`
            status, m["reason"] = "partial", "commit failed: " + r["error"]
    if m["worktree"]:
        m["git"] = worktrees.info(m["worktree"], m.get("base"), gitdir=m.get("gitdir"),
                                  untrusted=m.get("add_dirs") or ())
    if notes:
        m["note"] = "; ".join(notes)
    _finish(m, status, rc, delta, fail if status == "failed" else None)


def _plan_check(lane, pool, mode, meta, adapters, cfg, now, allow_spend):
    """Per-window est_cost of this job. Overage-capable pools are re-read and must fit (exit 4)."""
    tier = meta.get("tier") or "T1"
    kind = meta.get("kind") or ("read" if mode == "read" else "write")
    ledger = state.read_ledger()
    cost = lambda ws: {w.name: pick.estimate_cost(lane["pool"], tier, kind, w.name, ledger) for w in ws}
    if not pool.get("overage"):
        return cost([Window.from_dict(w) for w in pool.get("windows") or []])
    ws = discover.read_pool_windows(lane["pool"], adapters, cfg, now)
    # a model-scoped window (weekly:fable) only constrains that model
    ws = [w for w in ws or [] if ":" not in w.name or w.name.split(":", 1)[1] in lane["model"]]
    est, busy = cost(ws), _busy_cost(lane["pool"], None)
    if not allow_spend and (not ws or any(
            100 - effective_used(w, now) - busy.get(w.name, 0) < est[w.name] for w in ws)):
        _die(4, f"approval needed: this job would cross the plan limit of {lane['pool']} "
                f"(pass --allow-spend to accept overage)")
    return est


def exec_job(job_id):
    """Perform a job prepared by start_job (also the entry point of background runs)."""
    m = _load_meta(_jid(job_id))
    if m is None or m.get("status") != "running":
        return m
    m["pid"] = os.getpid()
    _save_meta(m)
    try:
        _execute(m)
    except BaseException:
        if m["status"] == "running":  # never leave a job "running"
            _finish(m, "failed", None, failure="error")
        raise
    return m


def _rollback(jd, cwd, wt, branch):
    """Undo a half-prepared job: its dir, and a worktree + branch this call created."""
    if wt is not None:
        discover.run_cmd(["git", "-C", str(cwd), "worktree", "remove", "--force", str(wt)], 60)
        shutil.rmtree(wt, ignore_errors=True)
        discover.run_cmd(["git", "-C", str(cwd), "worktree", "prune"], 60)
        discover.run_cmd(["git", "-C", str(cwd), "branch", "-D", branch], 60)
    shutil.rmtree(jd, ignore_errors=True)


def refuse_nested():
    if os.environ.get("LANES_DEPTH"):
        _die(3, "nested delegation refused: lanes run is not allowed inside a lanes worker")


def start_job(lane, mode, prompt_file, *, cwd, worktree, resume, bg, allow_spend, timeout_s, meta, add_dirs=(),
              commit=None, priority=None, audit=None):
    """Validate, prepare jobs/<id>/ (and a worktree for write jobs), then run it (inline, or detached
    when bg). Refusals exit with a code: 3 nested, 4 spend approval, 2 unavailable / no git repo.
    commit: None, True or a message; a write job that ends `done` is then committed by lanes itself (outside the
    worker's sandbox, hooks off). priority: None or "below-normal" for the CLI and everything it starts."""
    refuse_nested()
    adapters, cfg = load_adapters(), state.load_config()
    a = adapters.get(lane["cli"])
    if a is None:
        _die(2, f"unknown cli: {lane['cli']}")
    if audit:
        if mode != "read" or not a.get("audit_read") or allow_spend:
            _die(2, "audits require a read-only subscription adapter")
        # Only the internal audit worker uses this template. Never put the captured text in argv.
        a = {**a, "run": {"read": a["audit_read"]}, "stdin": "prompt"}
    pool = ((state.read_inventory(None) or {}).get("pools") or {}).get(lane["pool"])
    if pool is None:
        _die(2, "run lanes discover first")
    if audit and (pool["billing"] != "subscription" or pool["status"] != "usable"):
        _die(4, "audit reviewer subscription unavailable")
    if not _in_access(pool, lane):  # billing comes from the pool, so the lane must really belong to it
        _die(2, f"lane not in discovered access for {lane['pool']}")
    if mode != "read" and not (worktree or resume):
        _die(2, "write jobs need --worktree")
    if commit and mode == "read":
        _die(2, "--commit is for write jobs")
    if pool["billing"] in ("api", "unknown") and not allow_spend:
        _die(4, f"approval needed: {lane['pool']} is {pool['billing']}-billed")
    now = time.time()
    if pool["status"] in discover.DEAD or (
            pool["status"] == "exhausted" and (pool.get("exhausted_until") or _soonest_reset(pool, now)) > now):
        _die(2, f"{lane['pool']} unavailable: {pool['status']}")
    # an overage pool's fit check and the job's est_cost reservation (its meta) are one atomic step
    with state.reserve_lock() if pool.get("overage") else contextlib.nullcontext():
        est = _plan_check(lane, pool, mode, meta, adapters, cfg, now, allow_spend)
        if mode == "write_shell" and not (a.get("can_shell") or (lane["cli"] == "agy" and cfg.get("agy_allow_shell"))):
            _die(2, f"{lane['cli']} cannot run shell jobs")
        cwd = Path(cwd).resolve()
        extra = []
        for d in add_dirs:
            if not str(d).strip():  # Path("") is the current directory: an empty $VAR must not grant the checkout
                _die(2, "--add-dir needs a directory, got an empty value")
            if compat.WINDOWS and _drive_relative(str(d)):
                _die(2, f"--add-dir: give a fully qualified path, not {d!r} (it depends on a per-drive current directory)")
            p = (cwd / str(d)).resolve()  # relative values are relative to the job's cwd
            if not p.is_dir():
                _die(2, f"--add-dir is not a directory: {d}")
            for own, what in ((state.CACHE_DIR(), "the lanes cache"), (ROOT, "the lanes install")):
                own = own.resolve()
                if p == own or own in p.parents or p in own.parents:
                    _die(2, f"--add-dir {p} equals, contains or lies inside {what} directory ({own}); "
                            f"a worker must not write there")
            if str(p) not in extra:
                extra.append(str(p))
        if extra and not (a.get("add_dir") and mode in a["add_dir"]["modes"]):
            sys.stderr.write(f"lanes: {lane['cli']} does not take --add-dir in {mode} mode; ignored\n")
            extra = []  # only directories really passed to the CLI are recorded and announced
        use_wt = mode != "read" and bool(worktree or resume)
        if use_wt and not resume and discover.run_cmd(["git", "-C", str(cwd), "rev-parse", "--git-dir"], 30).returncode:
            _die(2, "write jobs need a git repo")

        jid = state.new_job_id()
        jd = state.job_dir(jid)
        os.chmod(jd, 0o700)
        wt = branch = snap = base = gitdir = repo = None
        made_wt = False
        try:
            if use_wt:
                if resume:
                    wt, branch = state.CACHE_DIR() / "worktrees" / _jid(resume), "lanes/" + resume
                    if not wt.is_dir():
                        _die(2, f"unknown worktree: {resume}")
                else:
                    wt, branch = state.CACHE_DIR() / "worktrees" / jid, "lanes/" + jid
                    r = discover.run_cmd(["git", "-C", str(cwd), "worktree", "add", "-b", branch, str(wt), "HEAD"], 60)
                    if r.returncode:
                        _die(2, "git worktree add failed (does the repo have a commit?)")
                    made_wt = True
                # The admin dir (<repo>/.git/worktrees/<id>) and the lead's checkout are recorded now, before any
                # worker runs: later git calls pin them instead of trusting the worker-writable <wt>/.git file.
                # A resumed worktree has already had a worker in it, so it takes them from the first job's meta.
                first = (_load_meta(resume) or {}) if resume else {}
                untrusted = [*(first.get("add_dirs") or []), *extra]
                try:
                    gitdir = first.get("gitdir") if resume else worktrees.admin_dir(wt, untrusted=untrusted)
                    if not gitdir:  # a worktree made before lanes recorded it: verified derivation
                        gitdir = worktrees.admin_dir(wt, untrusted=untrusted)
                except OSError as e:
                    raise GitFailed(f"cannot verify the worktree's git dir: {e}")
                common = Path(gitdir).parent.parent  # <repo>/.git: refs, objects, config, hooks
                for d in untrusted:  # a writable --add-dir there would let the worker rewrite what lanes' git reads
                    d = Path(d).resolve()
                    if d == common or common in d.parents or d in common.parents:
                        raise GitFailed(f"--add-dir {d} overlaps the repo's git dir ({common}); give a narrower directory")
                repo = first.get("repo") if resume else None
                if not repo:
                    r = discover.run_cmd(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], 30)
                    repo = r.stdout.strip() if not r.returncode else None
                snap = _snapshot(wt, gitdir)
                # base: what the worktree branched from, kept across --resume so `base..head` is the lane's work
                base = first.get("base") or worktrees.info(wt, gitdir=gitdir).get("head")
            prompt = compat.read_prompt(prompt_file)
            writable = extra if mode != "read" else []
            _put(jd / "prompt.txt", prompt if audit else preamble(writable, write=mode != "read") + "\n\n" + prompt)
            if lane["cli"] == "agy":
                out = outside_paths(prompt, [str(wt or cwd), *extra])
                if out:
                    sys.stderr.write(state.redact(f"lanes: agy reads only its working directory; the prompt names "
                                                  f"{out[0]} (pass --add-dir PATH to let it read there)\n"))
            for n in ("stdout.txt", "stderr.txt", "out.txt"):
                _put(jd / n)
            argv, stdin = build_argv(a, lane, mode, jd / "prompt.txt", jd / "out.txt", timeout_s, wt or cwd, extra)
            _put(jd / "argv.json", json.dumps({"argv": argv, "stdin": stdin}))
            _save_meta({"job": jid, "status": "running", "pool": lane["pool"], "cli": lane["cli"],
                        "provider": lane.get("provider"), "model": lane["model"], "effort": lane.get("effort") or "",
                        "mode": mode, "tier": meta.get("tier"), "kind": meta.get("kind"),
                        "task": state.redact(str(meta.get("task") or ""))[:120], "cwd": str(wt or cwd),
                        "worktree": str(wt) if wt else None, "branch": branch, "snap": snap, "resume_of": resume,
                        "add_dirs": extra, "started": time.time(), "timeout_s": timeout_s, "est_cost": est,
                        "base": base, "lane": Path(wt).name if wt else None, "commit": commit,
                        "gitdir": gitdir, "repo": repo,
                        "priority": priority, **({"audit": audit} if audit else {})})
        except GitFailed as e:
            _rollback(jd, cwd, wt if made_wt else None, branch)
            _die(2, str(e))
        except BaseException:
            _rollback(jd, cwd, wt if made_wt else None, branch)
            raise
    if bg:
        code = "import sys; sys.path.insert(0, sys.argv[1]); from lanelib import runner; runner.exec_job(sys.argv[2])"
        utf8 = ["-X", "utf8"] if compat.WINDOWS else []  # Windows: never the ANSI code page (see lanes.py)
        p = compat.popen_group([sys.executable, "-I", *utf8, "-c", code, str(SCRIPTS), jid], detached=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p.returncode = 0  # detached on purpose: nobody waits for it, so no "still running" ResourceWarning
    else:
        exec_job(jid)
    return jid


# ---- wait, mark, ledger ------------------------------------------------------------------------

def _reap(m):
    """A background job whose process vanished without finishing is failed, not running forever."""
    if m["status"] == "running" and m.get("pid") and not _alive(m["pid"]):
        if m.get("pgid"):
            # ponytail: a recycled pgid could hit a stranger; check the leader's start time if it ever bites
            compat.reap_group(m["pgid"])
        _finish(m, "failed", None, failure="died")
    return m


def wait_jobs(ids, timeout_s):
    """Block (2 s poll) until none of ids is running or timeout_s passes; -> one meta dict per id."""
    ids = [_jid(i) for i in ids]
    end = time.monotonic() + timeout_s
    while True:
        ms = [_reap(_load_meta(i) or {"job": i, "status": "unknown"}) for i in ids]
        left = end - time.monotonic()
        if left <= 0 or all(m["status"] != "running" for m in ms):
            return ms
        time.sleep(min(POLL, left))


def mark(job_id, outcome):
    """Record how the result turned out (e.g. accepted / rejected) on the job's ledger row."""
    m = _load_meta(_jid(job_id))
    if m is None:
        _die(2, f"unknown job: {job_id}")
    if m["status"] == "running":
        _die(2, f"job still running: {job_id}")
    state.update_ledger(job_id, outcome=state.redact(str(outcome))[:60])


def ledger(since=None):
    return state.read_ledger(since)
