"""Git operations for the trusted lanes wrapper."""
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from . import compat

EXCLUDE = ".lanes/"
_TIMEOUT = 60
_REPO_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX"}
_IDENTITY_ERROR = "no git identity (set user.name/user.email)"


def _git(wt, *args):
    """Run Git with bounded waits and byte-safe output for NUL-delimited paths."""
    env = {key: value for key, value in os.environ.items() if key not in _REPO_ENV}
    env.update(LC_ALL="C", GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        path = os.fspath(wt)
        if not path:
            raise ValueError("empty Git checkout path")
        with tempfile.TemporaryDirectory(prefix="lanes-hooks-") as hooks:
            argv = compat.resolve_argv(["git", "-C", path, "--no-pager", "-c", f"core.hooksPath={hooks}",
                                        "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false", *args])
            # Use files so a descendant holding an output handle cannot block the timeout path.
            with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                with compat.popen_group(argv, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err) as proc:
                    try:
                        rc = compat.wait(proc, _TIMEOUT)
                    except BaseException:
                        compat.kill_tree(proc.pid, proc)
                        raise
                    finally:
                        compat.close_job(proc)
                out.seek(0)
                err.seek(0)
                return subprocess.CompletedProcess(argv, rc, out.read().decode("utf-8", "surrogateescape"),
                                                   err.read().decode("utf-8", "replace"))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timeout")
    except (OSError, TypeError, ValueError) as e:
        return subprocess.CompletedProcess(args, 127, "", str(e))


def _message(text):
    return text.strip().splitlines()[0][:200] if text.strip() else ""


def _error(result):
    return _message(result.stderr) or f"git exited with status {result.returncode}"


def _output(result):
    if result.returncode:
        raise OSError(_error(result))
    return result.stdout


def _rev(wt, name):
    return _output(_git(wt, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}")).strip()


def ensure_exclude(wt):
    """Add EXCLUDE to the shared Git exclude file once, or raise OSError."""
    path = Path(_output(_git(wt, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")).rstrip("\r\n"))
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = EXCLUDE.encode()
    with path.open("a+b", buffering=0) as f, compat.exclusive(f.fileno()):
        f.seek(0)
        data = f.read()
        if entry not in data.splitlines():
            newline = b"\r\n" if b"\r\n" in data else b"\n"
            separator = newline if data and not data.endswith(b"\n") else b""
            f.write(separator + entry + newline)


def commit(wt, message):
    """Stage and commit the worktree, reporting its SHA, error and staged file count."""
    result = {"committed": None, "error": None, "files": 0}
    try:
        ensure_exclude(wt)
        _output(_git(wt, "add", "-A"))
        diff = _git(wt, "diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv")
        if diff.returncode == 0:
            return result
        if diff.returncode != 1:
            raise OSError(_error(diff))
        names = _output(_git(wt, "diff", "--cached", "--name-only", "--no-ext-diff", "--no-textconv", "-z"))
        result["files"] = names.count("\0")
        saved = _git(wt, "commit", "-m", message, "--no-verify")
        if saved.returncode and any(s in saved.stderr.lower() for s in (
            "identity unknown", "unable to auto-detect email address", "empty ident name", "empty ident email"
        )):
            raise OSError(_IDENTITY_ERROR)
        _output(saved)
        result["committed"] = _rev(wt, "HEAD")
    except (OSError, ValueError) as e:
        result["error"] = _message(str(e))
    return result


def _dirty(wt):
    fields = iter(_output(_git(wt, "status", "--porcelain", "-z", "--untracked-files=all")).split("\0"))
    paths = set()
    for field in fields:
        if field:
            paths.add(field[3:])
            if "R" in field[:2] or "C" in field[:2]:
                next(fields, None)  # -z puts the old name after the destination
    return sorted(paths)


def info(wt, base=None):
    """Report worktree revisions and up to 200 dirty paths. Missing worktrees have null fields."""
    result = dict.fromkeys(("worktree", "branch", "base", "head", "ahead", "dirty_files"))
    if wt is None or not Path(wt).is_dir():
        return result
    result.update(worktree=str(wt), base=base)
    try:
        result["branch"] = _output(_git(wt, "rev-parse", "--abbrev-ref", "HEAD")).strip()
        result["head"] = _rev(wt, "HEAD")
        result["dirty_files"] = _dirty(wt)[:200]
        if base is not None:
            start = _rev(wt, base)
            result["ahead"] = int(_output(_git(wt, "rev-list", "--count", f"{start}..{result['head']}")))
    except (OSError, ValueError):
        pass  # Keep fields we could read even if the base or repository is unavailable.
    return result


def sync(wt, onto):
    """Merge a revision into a clean worktree and abort a failed merge in progress."""
    result = {"ok": False, "head": None, "error": None, "conflicts": []}
    try:
        result["head"] = _rev(wt, "HEAD")
        if _dirty(wt):
            raise OSError("worktree is dirty")
        if _git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD").returncode == 0:
            raise OSError("merge already in progress")
        dest = _rev(wt, onto)
        merge = _git(wt, "merge", "--no-edit", "--no-verify", dest)
        if merge.returncode:
            error = _error(merge)
            if _git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD").returncode == 0:
                conflicts = _git(wt, "diff", "--name-only", "--diff-filter=U", "--no-ext-diff", "-z")
                if not conflicts.returncode:
                    result["conflicts"] = sorted(filter(None, conflicts.stdout.split("\0")))
                if result["conflicts"] and not merge.stderr.strip():
                    error = "merge conflicts"
                abort = _git(wt, "merge", "--abort")
                if abort.returncode:
                    error = f"merge abort failed: {_error(abort)}"
            raise OSError(error)
        result["head"] = _rev(wt, "HEAD")
        result["ok"] = True
    except (OSError, ValueError) as e:
        result["error"] = _message(str(e))
    return result


def _merged(wt_branch, target, repo):
    head, dest = _rev(repo, wt_branch), _rev(repo, target)
    ref = wt_branch if wt_branch.startswith("refs/heads/") else f"refs/heads/{wt_branch}"
    log = _output(_git(repo, "reflog", "show", "--format=%H%x00%gs", ref, "--"))
    # Lanes creates its branch from the then-current HEAD. The target might have advanced since.
    if any(line.startswith(head + "\0branch: Created from ") for line in log.splitlines()):
        return False
    ancestor = _git(repo, "merge-base", "--is-ancestor", head, dest)
    if ancestor.returncode == 0:
        return True
    if ancestor.returncode != 1:
        raise OSError(_error(ancestor))
    cherry = _output(_git(repo, "cherry", dest, head))
    return not any(line.startswith("+") for line in cherry.splitlines())


def merged(wt_branch, target, repo):
    """Detect ancestry or cherry-pick equivalence, excluding branches still at their creation tip.

    A squash of several commits is not detected. An unreadable branch or target returns False.
    """
    try:
        return _merged(wt_branch, target, repo)
    except (OSError, ValueError):
        return False


def _registered(wt):
    common = _output(_git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")).rstrip("\r\n")
    listing = _output(_git(common, "worktree", "list", "--porcelain", "-z"))
    entries = []
    for block in listing.rstrip("\0").split("\0\0"):
        entry = {}
        for field in block.split("\0"):
            key, _, value = field.partition(" ")
            entry[key] = value
        entries.append(entry)
    main = entries[0]
    if not main.get("worktree"):
        raise OSError("could not locate the main worktree")
    checkout = Path(main["worktree"]).resolve()
    for entry in entries[1:]:
        if "worktree" in entry and Path(entry["worktree"]).resolve() == wt:
            return checkout, main.get("branch"), entry.get("branch"), "locked" in entry
    raise OSError("worktree is not registered as a linked checkout")


def main_branch(wt):
    """The branch the repo's main checkout has checked out (what `lanes sync` merges by default)."""
    _, branch, _, _ = _registered(Path(wt).resolve())
    if not branch:
        raise OSError("the main checkout has no current branch; pass --onto")
    return branch.removeprefix("refs/heads/")


def _clear_readonly(func, path, exc_info):
    if not isinstance(exc_info[1], PermissionError) or compat.is_link(Path(path)):
        raise exc_info[1]
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    func(path)


def _remove(repo, root, wt):
    if root not in wt.parents or wt.resolve() != wt:
        raise OSError("worktree path changed before removal")
    removed = _git(repo, "worktree", "remove", "--force", str(wt))
    # Git can drop the registration even when its attempt to delete files fails.
    if removed.returncode and "failed to delete" not in removed.stderr:
        raise OSError(_error(removed))
    if wt.exists():
        if wt.resolve() != wt:
            raise OSError("worktree path changed before removal")
        kwargs = {"onerror": _clear_readonly} if compat.WINDOWS else {}
        shutil.rmtree(wt, **kwargs)


def gc(cache_dir, jobs, target=None, unmerged=False, dry_run=False):
    """Classify finished cache worktrees, optionally remove them, and return outcomes for the caller."""
    root = Path(cache_dir).resolve() / "worktrees"
    groups = {}
    for job in jobs:
        if job.get("worktree"):
            try:
                wt = Path(job["worktree"]).resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if root in wt.parents:
                groups.setdefault(wt, []).append(job)

    results = []
    for wt, group in groups.items():
        row = {"worktree": str(wt), "branch": group[0].get("branch"), "jobs": [j["job"] for j in group],
               "action": "kept", "outcome": None, "error": None}
        results.append(row)
        if any(j.get("status") == "running" for j in group) or not wt.is_dir():
            continue
        try:
            repo, main_branch, branch, locked = _registered(wt)
            if not branch:
                raise OSError("worktree has no checked-out branch")
            row["branch"] = branch.removeprefix("refs/heads/")
            dest = main_branch if target is None else target
            if not dest:
                raise OSError("main worktree has no current branch; supply a target")
            landed = _merged(branch, dest, repo)
            if not landed and not unmerged:
                continue
            if landed and not unmerged and _dirty(wt):  # merged tip, but newer uncommitted work on top
                row["error"] = "merged, but the worktree has uncommitted changes; kept"
                continue
            if locked:
                raise OSError("worktree is locked")
            if not dry_run:
                _remove(repo, root, wt)
            row["action"], row["outcome"] = ("removed:merged", "used") if landed else ("removed:unmerged", "wasted")
            if not dry_run:
                pruned = _git(repo, "worktree", "prune")
                deleted = _git(repo, "branch", "-D", "--", row["branch"])
                _output(pruned if pruned.returncode else deleted)
        except (OSError, ValueError) as e:
            row["error"] = _message(str(e))
    return results
