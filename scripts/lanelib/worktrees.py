"""Git operations for the trusted lanes wrapper."""
import contextlib
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

from . import compat

EXCLUDE = ".lanes/"
_TIMEOUT = 60
_WRITE_TIMEOUT = 300
_REPO_ENV = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX"}
_PATHSPEC_ENV = {"GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"}
_LOCKING = ("add", "commit", "merge", "update-index", "reset")  # commands lanes runs that take index.lock
_IDENTITY_ERROR = "no git identity (set user.name/user.email)"


def _invoke(checkout, *args, gitdir=None, timeout=_TIMEOUT, input_data=None):
    """Invoke Git in a trusted checkout or with an explicit lane admin directory."""
    env = {key: value for key, value in os.environ.items() if key.upper() not in _REPO_ENV}
    if input_data is not None:
        # Internal NUL-delimited path lists must use the pathspec rules of the invoking command.
        env = {key: value for key, value in env.items() if key.upper() not in _PATHSPEC_ENV}
    env.update(LC_ALL="C", GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    new_lock = None
    try:
        path = os.fspath(checkout)
        if not path:
            raise ValueError("empty Git checkout path")
        path = os.path.abspath(path)
        env["GIT_CEILING_DIRECTORIES"] = str(Path(path).parent)
        pinned = [] if gitdir is None else [f"--git-dir={gitdir}", f"--work-tree={path}"]
        if args and args[0] in ("diff", "status"):
            end = args.index("--") if "--" in args else len(args)
            flags = ("--no-ext-diff", "--no-textconv") if args[0] == "diff" else ()
            args = (*args[:end], *flags, "--ignore-submodules=all", *args[end:])
        with tempfile.TemporaryDirectory(prefix="lanes-hooks-") as hooks:
            argv = compat.resolve_argv(["git", *pinned, "-C", path, "--no-pager", "-c", f"core.hooksPath={hooks}",
                                        "-c", "core.fsmonitor=false", "-c", "maintenance.auto=false",
                                        "-c", "diff.ignoreSubmodules=all", "-c", "status.submoduleSummary=false",
                                        "-c", "submodule.recurse=false", *args])
            # Use files so a descendant holding an output handle cannot block the timeout path.
            stdin = contextlib.nullcontext(subprocess.DEVNULL) if input_data is None else tempfile.TemporaryFile()
            with stdin as source, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
                if input_data is not None:
                    source.write(input_data)
                    source.seek(0)
                if gitdir is not None and args and args[0] in _LOCKING:  # reads run with GIT_OPTIONAL_LOCKS=0
                    lock = Path(gitdir) / "index.lock"
                    try:
                        lock.lstat()
                    except FileNotFoundError:
                        new_lock = lock
                with compat.popen_group(argv, env=env, stdin=source, stdout=out, stderr=err) as proc:
                    try:
                        rc = compat.wait(proc, timeout)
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
        message = "timeout"
        if new_lock is not None:
            try:
                new_lock.unlink()
                message += "; removed index.lock"
            except FileNotFoundError:
                pass
            except OSError as e:
                message += f"; could not remove index.lock: {e}"
        return subprocess.CompletedProcess(args, 124, "", message)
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


def _linked_path(path, prefix=b""):
    if compat.is_link(path) or not path.is_file():
        raise OSError(f"invalid linked worktree metadata: {path}")
    data = path.read_bytes().rstrip(b"\r\n")
    if not data.startswith(prefix) or not data[len(prefix):] or b"\0" in data:
        raise OSError(f"invalid linked worktree metadata: {path}")
    return path.parent / os.fsdecode(data[len(prefix):])


def _common(wt, gitdir):
    return Path(_output(_invoke(wt, "rev-parse", "--path-format=absolute", "--git-common-dir",
                                gitdir=gitdir)).rstrip("\r\n"))


def _admin_dir(wt, untrusted):
    try:
        if compat.is_link(Path(wt)):
            raise OSError("worktree is a link")
        wt = Path(wt).resolve(strict=True)
        pointer = wt / ".git"
        # Check the on-disk relationship before allowing Git to read any repository config.
        admin = _linked_path(pointer, b"gitdir: ").resolve(strict=True)
        roots = [wt, *(Path(path).resolve() for path in untrusted)]
        if any(admin == root or root in admin.parents for root in roots):
            raise OSError("Git admin directory lies inside a worker-writable directory")
        common = _linked_path(admin / "commondir").resolve(strict=True)
        if admin != common / "worktrees" / admin.name:
            raise OSError("invalid linked worktree admin directory")
        if _linked_path(admin / "gitdir").resolve() != pointer:
            raise OSError("Git admin directory does not point back to the worktree")
        actual = Path(_output(_invoke(wt, "rev-parse", "--absolute-git-dir", gitdir=admin)).rstrip("\r\n"))
        if actual.resolve(strict=True) != admin or _common(wt, admin).resolve(strict=True) != common:
            raise OSError("invalid linked worktree admin directory")
        return str(admin)
    except (RuntimeError, ValueError) as e:
        raise OSError(f"invalid linked worktree metadata: {e}") from e


def admin_dir(wt, untrusted=()):
    """Return the absolute Git admin directory for a verified linked worktree; it must lie outside `untrusted`
    (worker-writable dirs) and point back to `wt`, else OSError."""
    return _admin_dir(wt, untrusted)


def _git(wt, *args, gitdir=None, timeout=_TIMEOUT, untrusted=(), input_data=None):
    if compat.is_link(Path(wt)):
        raise OSError("worktree is a link")
    gitdir = _admin_dir(wt, untrusted) if gitdir is None else gitdir
    return _invoke(wt, *args, gitdir=gitdir, timeout=timeout, input_data=input_data)


def run(wt, *args, gitdir=None, timeout=60, untrusted=()):
    """Run Git using pinned or verified lane metadata and return its result."""
    return _git(wt, *args, gitdir=gitdir, timeout=timeout, untrusted=untrusted)


def _rev(wt, name, gitdir=None):
    return _output(_invoke(wt, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}",
                           gitdir=gitdir)).strip()


def ensure_exclude(wt, gitdir=None, untrusted=()):
    """Add EXCLUDE to the shared Git exclude file once, or raise OSError."""
    gitdir = _admin_dir(wt, untrusted) if gitdir is None else gitdir
    common = _common(wt, gitdir).resolve(strict=True)
    path = common / "info" / "exclude"
    if compat.is_link(path.parent) or compat.is_link(path):
        raise OSError("Git info/exclude is a link")
    path.parent.mkdir(exist_ok=True)
    entry = EXCLUDE.encode()
    with path.open("a+b", buffering=0) as f, compat.exclusive(f.fileno()):
        f.seek(0)
        data = f.read()
        if entry not in data.splitlines():
            newline = b"\r\n" if b"\r\n" in data else b"\n"
            separator = newline if data and not data.endswith(b"\n") else b""
            f.write(separator + entry + newline)


def _walk(wt, prepare=None, skip_git=False):
    """Walk top down, pruning links and letting callers prepare directories before scanning."""
    pending = [wt]
    while pending:
        directory = pending.pop()
        if compat.is_link(directory):
            yield directory, True
            continue
        if prepare is not None:
            prepare(directory)
        for entry in sorted(directory.iterdir()):
            if skip_git and entry == wt / ".git":
                continue
            linked = compat.is_link(entry)
            yield entry, linked
            if not linked and entry.is_dir():
                pending.append(entry)


def links(wt):
    """Return sorted paths of links below the worktree, skipping its root .git entry."""
    wt = Path(wt)
    if compat.is_link(wt):
        raise OSError("worktree is a link")
    return sorted(entry.relative_to(wt).as_posix() for entry, linked in _walk(wt, skip_git=True) if linked)


def _head_entries(wt, gitdir):
    tree = _git(wt, "ls-tree", "-r", "-z", "HEAD", gitdir=gitdir)
    if tree.returncode == 128:
        head = _git(wt, "rev-parse", "--verify", "--quiet", "HEAD", gitdir=gitdir)
        if head.returncode == 1:  # An unborn branch has no entries to compare.
            return {}
    entries = {}
    for record in filter(None, _output(tree).split("\0")):
        header, path = record.split("\t", 1)
        mode, _, oid = header.split()
        entries[path] = (mode, oid)
    return entries


def _index_entries(wt, gitdir):
    raw = _output(_git(wt, "ls-files", "--stage", "-z", gitdir=gitdir))
    entries = {}
    for record in filter(None, raw.split("\0")):
        header, path = record.split("\t", 1)
        mode, oid, _ = header.split()
        entries[path] = (mode, oid)
    return entries


def _staged_link(wt, linked, head, index, gitlinks, gitdir):
    candidates = []
    for path in linked:
        if any(parent.as_posix() in gitlinks for parent in PurePosixPath(path).parents):
            continue
        mode, oid = head.get(path, (None, None))
        link = Path(wt) / path
        if mode == "120000" and link.is_symlink():
            target = _output(_git(wt, "cat-file", "blob", oid, gitdir=gitdir))
            actual = os.readlink(link)
            if compat.WINDOWS:  # Git for Windows writes the target with backslashes
                actual, target = actual.replace("\\", "/"), target.replace("\\", "/")
            if actual == target:
                continue
        candidates.append(path)
    if not candidates:
        return None
    # Prefix paths to pass literal names, including POSIX names that start with a colon.
    paths = "".join(f"./{path}\0" for path in candidates).encode("utf-8", "surrogateescape")
    ignored = _git(wt, "check-ignore", "--no-index", "-z", "--stdin", gitdir=gitdir, input_data=paths)
    if ignored.returncode not in (0, 1):
        _output(ignored)
    excluded = set(ignored.stdout.split("\0"))
    tracked_dirs = {parent.as_posix() for entry in index for parent in PurePosixPath(entry).parents}
    # Windows and macOS filesystems ignore case: an ignored `Foo` link would still replace tracked `foo`
    fold = (lambda x: x.casefold()) if compat.WINDOWS or sys.platform == "darwin" else (lambda x: x)
    tracked = {fold(x) for x in (*index, *tracked_dirs)}
    return next((path for path in candidates if f"./{path}" not in excluded or fold(path) in tracked), None)


def _stage(wt, indexed_gitlinks, gitdir):
    args = ("add", "-A")
    if indexed_gitlinks:
        # git add refreshes submodule status even with diff.ignoreSubmodules=all.
        # Update gitlink pointers through the index without scanning the nested checkout.
        excluded = "".join(f":(exclude,literal){path}\0" for path in indexed_gitlinks)
        paths = (".\0" + excluded).encode("utf-8", "surrogateescape")
        _output(_git(wt, *args, "--pathspec-from-file=-", "--pathspec-file-nul", gitdir=gitdir,
                     timeout=_WRITE_TIMEOUT, input_data=paths))
        paths = "".join(f"{path}\0" for path in indexed_gitlinks).encode("utf-8", "surrogateescape")
        _output(_git(wt, "update-index", "--add", "--remove", "-z", "--stdin", gitdir=gitdir,
                     timeout=_WRITE_TIMEOUT, input_data=paths))
    else:
        _output(_git(wt, *args, gitdir=gitdir, timeout=_WRITE_TIMEOUT))


def commit(wt, message, gitdir=None, untrusted=()):
    """Stage and commit the worktree, reporting its SHA, error and staged file count."""
    result = {"committed": None, "error": None, "files": 0}
    try:
        linked = links(wt)
        gitdir = _admin_dir(wt, untrusted) if gitdir is None else gitdir
        ensure_exclude(wt, gitdir=gitdir)
        head = _head_entries(wt, gitdir)
        index = _index_entries(wt, gitdir)
        indexed_gitlinks = {path: oid for path, (mode, oid) in index.items() if mode == "160000"}
        if linked:
            unsafe = _staged_link(wt, linked, head, index, indexed_gitlinks, gitdir)
            if unsafe is not None:
                raise OSError(f"worktree has a link: {unsafe}")
        _stage(wt, indexed_gitlinks, gitdir)
        # The submodule-safe diff omits staged gitlinks as well as nested dirtiness.
        old_gitlinks = {path: oid for path, (mode, oid) in head.items() if mode == "160000"}
        gitlinks = {path: oid for path, (mode, oid) in _index_entries(wt, gitdir).items() if mode == "160000"}
        for path in gitlinks:
            if path not in old_gitlinks:
                _output(_git(wt, "reset", "-q", "--no-refresh", gitdir=gitdir))
                result["error"] = f"nested git repository at {path}; not committed"
                return result
        names = _output(_git(wt, "diff", "--cached", "--name-only", "-z", gitdir=gitdir))
        changed = set(filter(None, names.split("\0")))
        changed.update(path for path in old_gitlinks.keys() | gitlinks.keys()
                       if old_gitlinks.get(path) != gitlinks.get(path))
        result["files"] = len(changed)
        if not changed:
            return result
        saved = _git(wt, "commit", "-m", message, "--no-verify", gitdir=gitdir, timeout=_WRITE_TIMEOUT)
        if saved.returncode and any(s in saved.stderr.lower() for s in (
            "identity unknown", "unable to auto-detect email address", "empty ident name", "empty ident email"
        )):
            raise OSError(_IDENTITY_ERROR)
        _output(saved)
        result["committed"] = _rev(wt, "HEAD", gitdir)
    except (OSError, ValueError) as e:
        result["error"] = _message(str(e))
    return result


def _dirty(wt, gitdir):
    fields = iter(_output(_git(wt, "status", "--porcelain", "-z", "--untracked-files=all",
                              gitdir=gitdir)).split("\0"))
    paths = set()
    for field in fields:
        if field:
            paths.add(field[3:])
            if "R" in field[:2] or "C" in field[:2]:
                next(fields, None)  # -z puts the old name after the destination
    return sorted(paths)


def info(wt, base=None, gitdir=None, untrusted=()):
    """Report worktree revisions and up to 200 dirty paths. Missing worktrees have null fields."""
    result = dict.fromkeys(("worktree", "branch", "base", "head", "ahead", "dirty_files"))
    if wt is None or not Path(wt).is_dir():
        return result
    result.update(worktree=str(wt), base=base)
    try:
        gitdir = _admin_dir(wt, untrusted) if gitdir is None else gitdir
        result["branch"] = _output(_git(wt, "rev-parse", "--abbrev-ref", "HEAD", gitdir=gitdir)).strip()
        result["head"] = _rev(wt, "HEAD", gitdir)
        result["dirty_files"] = _dirty(wt, gitdir)[:200]
        if base is not None:
            start = _rev(wt, base, gitdir)
            result["ahead"] = int(_output(_git(wt, "rev-list", "--count", f"{start}..{result['head']}",
                                               gitdir=gitdir)))
    except (OSError, ValueError):
        pass  # Keep fields we could read even if the base or repository is unavailable.
    return result


def sync(wt, onto, gitdir=None, untrusted=()):
    """Merge a revision into a clean worktree and abort a failed merge in progress."""
    result = {"ok": False, "head": None, "error": None, "conflicts": []}
    try:
        gitdir = _admin_dir(wt, untrusted) if gitdir is None else gitdir
        result["head"] = _rev(wt, "HEAD", gitdir)
        if _dirty(wt, gitdir):
            raise OSError("worktree is dirty")
        if _git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", gitdir=gitdir).returncode == 0:
            raise OSError("merge already in progress")
        dest = _rev(wt, onto, gitdir)
        merge = _git(wt, "merge", "--no-edit", "--no-verify", dest, gitdir=gitdir, timeout=_WRITE_TIMEOUT)
        if merge.returncode:
            error = _error(merge)
            if _git(wt, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", gitdir=gitdir).returncode == 0:
                conflicts = _git(wt, "diff", "--name-only", "--diff-filter=U", "-z", gitdir=gitdir)
                if not conflicts.returncode:
                    result["conflicts"] = sorted(filter(None, conflicts.stdout.split("\0")))
                if result["conflicts"] and not merge.stderr.strip():
                    error = "merge conflicts"
                abort = _git(wt, "merge", "--abort", gitdir=gitdir, timeout=_WRITE_TIMEOUT)
                if abort.returncode:
                    error = f"merge abort failed: {_error(abort)}"
            raise OSError(error)
        result["head"] = _rev(wt, "HEAD", gitdir)
        result["ok"] = True
    except (OSError, ValueError) as e:
        result["error"] = _message(str(e))
    return result


def _rgit(common, *args, timeout=_TIMEOUT):
    """Repository-level git (refs, history, worktree list) on the repo's own git dir, which no worker can write:
    never through a checkout, whose `.git` file a worker may have rewritten."""
    return _invoke(common, *args, gitdir=str(common), timeout=timeout)


def _merged(wt_branch, target, repo):
    ref = wt_branch if wt_branch.startswith("refs/heads/") else f"refs/heads/{wt_branch}"
    # full refs only, on the repo's own git dir: a tag named like the lane must not stand in for it
    head, dest = _rev(repo, ref, gitdir=str(repo)), _rev(repo, target, gitdir=str(repo))
    log = _output(_rgit(repo, "reflog", "show", "--format=%H%x00%gs", ref, "--"))
    # Lanes creates its branch from the then-current HEAD. The target might have advanced since.
    if any(line.startswith(head + "\0branch: Created from ") for line in log.splitlines()):
        return False
    ancestor = _rgit(repo, "merge-base", "--is-ancestor", head, dest)
    if ancestor.returncode == 0:
        return True
    if ancestor.returncode != 1:
        raise OSError(_error(ancestor))
    return _landed(head, dest, repo)


def _landed(head, dest, repo):
    """True when every file the lane changed since the merge base is byte-identical (same blob and mode) in the
    target, or deleted there too: the lane's work is in the target even if it came by squash or cherry-pick.
    `git cherry` is not used: its patch ids ignore whitespace, so a different change could pass for the same one."""
    found = _rgit(repo, "merge-base", "--all", head, dest)
    if found.returncode == 1:  # unrelated histories: nothing of the lane can be in the target
        return False
    bases = _output(found).split()
    if len(bases) != 1:  # criss-cross history: one base could hide a conflict resolution that did not land
        return False
    # diff-tree compares the two trees only, gitlink (submodule pointer) changes included
    fields = _output(_rgit(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-abbrev", bases[0], head)).split("\0")
    changes = {}
    for header, path in zip(fields[::2], fields[1::2]):
        if not header.startswith(":"):
            raise OSError("unexpected git diff --raw output")
        _, new_mode, _, new_oid, status = header[1:].split()
        changes[path] = (status[:1], new_mode, new_oid)
    if not changes:
        return False  # nothing to have landed
    tree = {}
    for record in filter(None, _output(_rgit(repo, "ls-tree", "-r", "-z", "--full-tree", dest)).split("\0")):
        meta, path = record.split("\t", 1)
        mode, _, oid = meta.split()
        tree[path] = (mode, oid)
    for path, (status, mode, oid) in changes.items():
        if (path in tree) if status == "D" else tree.get(path) != (mode, oid):
            return False
    return True


def merged(wt_branch, target, repo):
    """Merged by ancestry, or every file the lane changed is identical in the target (squash merges count while
    the target has not changed those files again). A branch still at its creation tip, or unreadable, is not merged.
    """
    try:
        if not (Path(repo) / ".git").exists() and (Path(repo) / "HEAD").is_file():
            common = Path(repo)  # already a git dir
        else:  # a trusted checkout, main or linked (it may track a file named HEAD)
            common = Path(_output(_invoke(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).strip())
        if not target.startswith("refs/"):  # branch first, so a tag with the same name cannot shadow it
            target = next((r for r in (f"refs/heads/{target}", f"refs/tags/{target}")
                           if not _rgit(common, "show-ref", "--verify", "--quiet", r).returncode), target)
        return _merged(wt_branch, target, common)
    except (OSError, ValueError):
        return False


def _registrations(repo):
    listing = _output(_rgit(repo, "worktree", "list", "--porcelain", "-z"))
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
    return main, entries[1:]


def main_branch(wt, gitdir=None, repo=None, untrusted=()):
    """The branch the repo's main checkout has checked out (what `lanes sync` merges by default)."""
    if gitdir is not None:
        common = Path(gitdir).parent.parent
    elif repo is not None:  # the lead's own checkout, recorded by lanes
        common = Path(_output(_invoke(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).strip())
    else:
        common = Path(_admin_dir(wt, untrusted)).parent.parent
    main, entries = _registrations(common)
    lead = _registration(repo, [main, *entries]) if repo and _canonical(repo) != _canonical(wt) else {}
    branch = lead.get("branch") or main.get("branch")
    if not branch:
        raise OSError("the main checkout has no current branch; pass --onto")
    return branch.removeprefix("refs/heads/")


def _canonical(path):
    """Resolved path (Git for Windows may report 8.3 short names), or the absolute one if it cannot be resolved."""
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return Path(os.path.abspath(path))


def _registration(wt, entries):
    wt = _canonical(wt)
    return next((entry for entry in entries if entry.get("worktree") and _canonical(entry["worktree"]) == wt), {})


def _make_writable(path):
    st = path.lstat()
    mode = st.st_mode
    if not stat.S_ISDIR(mode) and st.st_nlink > 1 and not mode & stat.S_IWRITE:
        # a hard link to a read-only file elsewhere: clearing the attribute would change that file too
        raise OSError(f"{path.name} is a read-only file with other hard links; remove the worktree by hand")
    required = stat.S_IRWXU if stat.S_ISDIR(mode) else 0
    if compat.WINDOWS:
        required = stat.S_IWRITE
    if mode & required != required:
        path.chmod(mode | required)


def _delete_tree(wt):
    pending = [(wt, False)]
    while pending:
        path, scanned = pending.pop()
        if compat.is_link(path):
            compat.remove_link(path)
        elif path.is_dir():
            if scanned:
                path.rmdir()
            else:
                _make_writable(path)
                pending.append((path, True))
                pending.extend((entry, False) for entry in path.iterdir())
        else:
            _make_writable(path)
            path.unlink()


def _remove(common, root, wt, gitdir):
    """Delete a lane worktree without asking git to look inside it (git would follow its `.git` file): links are
    removed without being followed, the rest bottom-up, then only this lane's own admin dir is dropped."""
    if wt.parent != root or compat.is_link(wt) or wt.resolve() != wt:
        raise OSError("worktree path changed before removal")
    for entry, linked in _walk(wt, prepare=_make_writable):
        if linked:
            compat.remove_link(entry)
    if compat.is_link(wt) or wt.resolve() != wt:
        raise OSError("worktree path changed before removal")
    if wt.exists():
        _delete_tree(wt)
    _drop_registration(common, wt, gitdir)


def _drop_registration(repo, wt, gitdir):
    """Delete this lane's own admin dir if git left it behind. Never `git worktree prune`: that would also drop
    the registration of any other worktree that is merely offline (an unplugged drive)."""
    if not gitdir:
        return
    admin = Path(gitdir)
    common = _canonical(repo)
    if not admin.exists() or _canonical(admin).parent != common / "worktrees" or compat.is_link(admin):
        return
    try:
        points = _canonical(_linked_path(admin / "gitdir"))
    except OSError:
        return
    if points == _canonical(wt) / ".git":
        _delete_tree(admin)


def _nested_repos(wt):
    """Git data lanes' pinned git cannot see, found without following links: a root `.git` that is not the plain
    gitfile git wrote (a worker could have committed into its own repo there), any `.git` below the root (submodule
    checkouts, clones, `git init` in an ignored dir) and bare repositories (HEAD + objects + refs)."""
    root = Path(wt) / ".git"
    found = [".git"] if compat.is_link(root) or (root.exists() and not root.is_file()) else []
    def kind(path):  # "file", "dir" or None, never following a link or junction
        try:
            if compat.is_link(path):
                return None
            mode = path.lstat().st_mode
        except OSError:
            return None
        return "dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else None
    for entry, linked in _walk(wt, skip_git=True):
        name = entry.name.casefold() if compat.WINDOWS or sys.platform == "darwin" else entry.name
        if name == ".git":  # a link named .git counts too; Windows and macOS find `.GIT` as well
            found.append(entry.relative_to(wt).as_posix())
        elif not linked and kind(entry) == "dir" and all(os.path.lexists(entry / m) for m in ("HEAD", "objects", "refs")):
            found.append(entry.relative_to(wt).as_posix())  # markers may be links: their presence is enough
    return found


def gc(cache_dir, jobs, target=None, unmerged=False, dry_run=False):
    """Classify finished cache worktrees, optionally remove them, and return outcomes for the caller."""
    root = Path(cache_dir).resolve() / "worktrees"
    groups = {}
    for job in jobs:
        stored = job.get("worktree")
        if not stored:
            continue
        error = None
        try:
            path = Path(stored)
            wt = path.resolve(strict=True)
            if wt.parent != root or compat.is_link(wt) or compat.is_link(path):
                continue
        except FileNotFoundError:  # already removed (by an earlier gc or by hand): nothing to report
            continue
        except (OSError, RuntimeError, TypeError, ValueError) as e:
            wt = str(stored)
            error = f"could not resolve worktree path: {_message(str(e))}"
        groups.setdefault((wt, error), []).append(job)

    results = []
    for (wt, error), group in groups.items():
        row = {"worktree": str(wt), "branch": group[0].get("branch"), "jobs": [j["job"] for j in group],
               "action": "kept", "outcome": None, "error": error}
        results.append(row)
        if error or any(j.get("status") == "running" for j in group) or not wt.is_dir():
            continue
        try:
            meta = next((job for job in group if job.get("repo") and job.get("gitdir") and job.get("branch")),
                        group[0])
            repo, gitdir, branch = meta.get("repo"), meta.get("gitdir"), meta.get("branch")
            if not gitdir:
                untrusted = [path for job in group for path in job.get("add_dirs") or ()]
                gitdir = _admin_dir(wt, untrusted)
            common = Path(gitdir).parent.parent  # <repo>/.git: every repository-level call goes here
            main, entries = _registrations(common)
            entry = _registration(wt, entries)
            branch = branch or entry.get("branch")
            if not branch:
                raise OSError("worktree has no checked-out branch")
            full = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
            if entry.get("branch") != full:  # detached HEAD or another branch: its commits are not the lane branch's
                raise OSError("the worktree is not on its lane branch (detached or switched); kept")
            row["branch"] = branch.removeprefix("refs/heads/")
            # merged into the branch of the checkout the lead ran lanes from (recorded `repo`), else the main checkout's
            lead = _registration(repo, [main, *entries]) if repo and _canonical(repo) != _canonical(wt) else {}
            dest = (lead.get("branch") or main.get("branch")) if target is None else target
            if not dest:
                raise OSError("main worktree has no current branch; supply a target")
            # a full ref, never a short name a same-named tag could shadow; a branch or tag other than the lane's
            # own (`lanes/x~0` would make a lane its own target)
            candidates = [dest] if dest.startswith("refs/") else [f"refs/heads/{dest}", f"refs/tags/{dest}"]
            dest_ref = next((r for r in candidates if r.startswith(("refs/heads/", "refs/tags/"))
                             and not _rgit(common, "show-ref", "--verify", "--quiet", r).returncode), None)
            fold = (lambda x: x.casefold()) if compat.WINDOWS or sys.platform == "darwin" else (lambda x: x)  # NTFS/APFS refs
            if dest_ref is None or fold(dest_ref) == fold(f"refs/heads/{row['branch']}"):
                raise OSError(f"target {dest!r} is not a branch or tag other than the lane's own; pass --target REF")
            base = next((j.get("base") for j in group if j.get("base")), None)
            if base and _rev(common, full, gitdir=str(common)) == base:
                landed = False  # still at the commit it was made from (a repo without reflogs cannot tell us)
            else:
                landed = _merged(branch, dest_ref, common)
            if not landed and not unmerged:
                continue
            dirty = info(wt, gitdir=gitdir)["dirty_files"]  # --unmerged too: uncommitted work is never removed
            if dirty is None:  # cannot tell (admin dir gone, git failed): keep, never guess
                raise OSError("could not verify the worktree is clean; kept")
            if dirty:
                raise OSError("the worktree has uncommitted changes; kept (commit or discard them first)")
            if "locked" in entry:
                raise OSError("worktree is locked")
            head_links = {k: v for k, v in _head_entries(wt, gitdir).items() if v[0] == "160000"}
            index_links = {k: v for k, v in _index_entries(wt, gitdir).items() if v[0] == "160000"}
            if head_links != index_links:  # status ignores submodules, so a staged pointer change hides there
                raise OSError("a submodule pointer change is staged but not committed; kept")
            for path in head_links:  # an uninitialized submodule dir is invisible to status: files there are drafts
                sub = wt / path
                if compat.is_link(sub) or (os.path.lexists(sub) and (not sub.is_dir() or any(sub.iterdir()))):
                    raise OSError(f"files in submodule path {path} that git does not track here; kept")
            # lanes' git ignores submodules, so work inside a populated one is invisible to the dirty check
            nested = _nested_repos(wt)
            if nested:
                raise OSError(f"holds a nested git repository ({nested[0]}); remove it by hand; kept")
            if not dry_run:
                _remove(common, root, wt, gitdir)
            row["action"], row["outcome"] = ("removed:merged", "used") if landed else ("removed:unmerged", "wasted")
            if not dry_run:
                _output(_rgit(common, "branch", "-D", "--", row["branch"]))
        except (OSError, ValueError) as e:
            row["error"] = _message(str(e))
    return results
