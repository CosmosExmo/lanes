#!/usr/bin/env python3
"""lanes: spread agent work across your subscriptions. Thin CLI over lanelib."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

if os.name == "nt" and not sys.flags.utf8_mode and __name__ == "__main__" and not os.environ.get("LANES_UTF8_REEXEC"):
    # Windows defaults to the ANSI code page (cp1254, cp1252...): prompt files, child output and JSON would be
    # read and written in it, and claude reads the prompt file on stdin as UTF-8. Re-run in UTF-8 mode.
    # (The lanes.cmd launcher passes -X utf8 itself, so this runs only for `python scripts/lanes.py`.)
    import subprocess
    from lanelib import compat
    if hasattr(sys, "orig_argv"):  # 3.10+
        _argv = sys.orig_argv[1:]
    else:  # 3.9: keep the isolation flags sys.argv lost
        _argv = [f for f, on in (("-I", sys.flags.isolated), ("-E", sys.flags.ignore_environment),
                                 ("-s", sys.flags.no_user_site)) if on and not (f != "-I" and sys.flags.isolated)]
        _argv += sys.argv
    _child = subprocess.Popen([sys.executable, "-X", "utf8", *_argv], env={**os.environ, "LANES_UTF8_REEXEC": "1"})
    if "--bg" not in sys.argv:  # a --bg wrapper must outlive us even where it cannot break away from our job
        compat.attach_kill_on_close(_child)  # killing this process must also end the real lanes and its agent
    while True:
        try:
            raise SystemExit(compat.wait(_child))
        except KeyboardInterrupt:  # Ctrl-C reaches both; the child handles it (it kills its agent), we wait
            continue

os.environ.pop("LANES_UTF8_REEXEC", None)  # only this process skips the re-exec, not the agents it starts

from lanelib import compat, discover, pick, procs, results, runner, selftest, state, worktrees  # noqa: E402


def out(text):
    print(state.redact(str(text)))


def emit(args, data, lines):
    if args.json:
        out(json.dumps(data))
    else:
        for l in lines:
            out(l)


def load_inv():
    inv = state.read_inventory(discover.QUOTA_TTL)
    if inv is None:
        inv = discover.discover(runner.load_adapters(), state.load_config(), False, False, time.time())
    return inv


def self_pool():
    return discover.detect_self_pool(os.environ, runner.load_adapters())


def fmt_pool(p, now):
    ws = []
    for w in p["windows"]:
        left = max(w["resets_at"] - now, 0)
        ws.append(f"{w['name']}={w['used_pct']:.0f}% (resets {int(left // 86400)}d)" if left >= 86400
                  else f"{w['name']}={w['used_pct']:.0f}% (resets {int(left // 3600)}h)")
    via = ",".join(a["cli"] for a in p.get("access") or []) or p["cli"]
    return "  ".join([p["id"], p["status"], p["billing"], *ws, "via " + via])


def new_unmapped(inv, caps):
    """Unmapped models the user has not been asked about yet."""
    pools = {k: discover.Pool.from_dict(v) for k, v in inv["pools"].items()}
    acked = state.read_acked()
    return [u for u in pick.unmapped(pools, caps) if pick.ack_key(u) not in acked]


def hint_unmapped(inv, caps):
    """One stderr line for the agent (never part of the --json data) when a pool lists models no rule covers."""
    items = new_unmapped(inv, caps)
    if items:
        print(state.redact(f"lanes: {len(items)} model(s) no capabilities rule covers, so they are not routed: "
                           + ", ".join(u["model"] for u in items)
                           + ". After the user's task, see SKILL.md \"Unmapped models\" (`lanes unmapped`)."),
              file=sys.stderr)


def cmd_discover(args):
    inv = discover.discover(runner.load_adapters(), state.load_config(), args.refresh, args.probe, time.time())
    now = time.time()
    emit(args, inv, [fmt_pool(p, now) for p in inv["pools"].values()])
    hint_unmapped(inv, pick.load_caps())


def cmd_unmapped(args):
    caps = pick.load_caps()
    items = new_unmapped(load_inv(), caps)
    url = pick.issue_url(items, discover.VERSION) if items else None
    if args.ack:
        state.add_acked(pick.ack_key(u) for u in items)
    emit(args, {"unmapped": items, "issue_url": url, "acked": bool(args.ack and items)},
         [f"{u['model']}  pool={u['pool']}  via {u['cli']}" + (f"/{u['provider']}" if u.get("provider") else "")
          for u in items] + ([f"report: {url}"] if url else ["no unmapped models"])
         + (["marked as asked; they will not be raised again"] if args.ack and items else []))


def stale_windows(inv, now):
    return any(p["status"] in ("usable", "exhausted", "quota_unknown") and any(w["resets_at"] <= now for w in p["windows"])
               for p in inv["pools"].values())


def cmd_pick(args):
    inv = load_inv()
    if stale_windows(inv, time.time()):  # a cached window already reset: read the new one before ranking
        inv = discover.discover(runner.load_adapters(), state.load_config(), True, False, time.time())
    pools = {k: discover.Pool.from_dict(v) for k, v in inv["pools"].items()}
    caps = pick.load_caps()
    req = pick.Request(args.tier, args.kind, args.task or "", args.needs_shell, args.author_pool,
                       own_pool(args.from_pool), args.n)
    cands = pick.rank(pools, caps, runner.load_adapters(), state.load_config(), req,
                      state.read_ledger(), time.time())
    emit(args, [c.to_dict() for c in cands],
         [f"{c.pool}  {c.cli}  {(c.provider + '/') if c.provider else ''}{c.model}  {c.effort}  "
          f"fits={c.fits} urgency={c.urgency:.1f} brake={c.brake} approval={c.needs_approval}  {c.reason}"
          for c in cands])
    if args.kind == "review":
        warn = results.review_warning(cands, args.author_pool)
        if warn:
            print(state.redact("lanes: " + warn), file=sys.stderr)
    hint_unmapped(inv, caps)


def own_pool(from_pool, required=False):
    """--from <pool> | none, else the detected harness pool; unknown + required is an error (never skip silently)."""
    if from_pool is not None:
        return None if from_pool == "none" else from_pool
    own = self_pool()
    if own is None and required:
        runner._die(2, "cannot tell your own pool; pass --from <pool> or --from none")
    return own


def cmd_run(args):
    runner.refuse_nested()
    if args.pool == own_pool(args.from_pool, True) and not args.allow_self:
        runner._die(2, f"{args.pool} is your own pool; use a native subagent")
    lane = {"pool": args.pool, "cli": args.cli, "provider": args.provider, "model": args.model,
            "effort": args.effort}
    cfg = state.load_config()
    kind = args.kind or ("read" if args.mode == "read" else "write")
    timeout = results.resolve_timeout(cfg, args.cli, kind, args.timeout)
    commit = args.commit_message or args.commit or (bool(cfg.get("commit")) and args.mode != "read") or None
    priority = args.priority or cfg.get("priority") or None
    if priority not in (None, "below-normal"):
        runner._die(2, f"config priority must be \"below-normal\" or unset, not {priority!r}")
    jid = runner.start_job(lane, args.mode, args.prompt_file, cwd=os.getcwd(), worktree=args.worktree,
                           resume=args.resume, bg=args.bg, allow_spend=args.allow_spend,
                           timeout_s=timeout, meta={"tier": args.tier, "kind": args.kind, "task": args.task},
                           add_dirs=args.add_dir, commit=commit, priority=priority)
    if args.bg:
        emit(args, {"job": jid, "status": "running"}, [jid])
        print(f"lanes: {jid} runs detached and nothing will notify you when it ends; "
              f"collect it with `lanes wait {jid}` before you end your turn", file=sys.stderr)
        return
    m = runner.wait_jobs([jid], 5)[0]
    ans = state.job_dir(jid) / "out.txt"
    m["answer"] = ans.read_text() if ans.is_file() else ""
    emit(args, m, [status_line(m)] + ([m["answer"]] if m["answer"] else []))
    code = verdict([m])
    if code:
        raise SystemExit(code)


def status_line(m):
    """`<job> <status>`, plus the worktree id (what --resume and gc take), the commit and how far it got."""
    line = f"{m['job']} {m['status']}"
    if m.get("lane") and m["lane"] != m["job"]:
        line += f" worktree={m['lane']}"
    if m.get("committed"):
        line += f" committed={m['committed'][:12]}"
    if m.get("status") == "done" and m.get("note"):  # verdict() prints notes only for failures
        line += f"  note: {m['note']}"
    g = m.get("git") or {}
    if g.get("head"):
        line += f" branch={g.get('branch')} base={str(g.get('base'))[:12]} head={g['head'][:12]} ahead={g.get('ahead')}"
        if g.get("dirty_files"):
            line += f" dirty={len(g['dirty_files'])}"
    return line


def verdict(ms):
    """0 all done; 2 still running (timeout); 6 any failed/limit/partial/no_changes. One stderr line per bad job."""
    code = 0
    pools = (state.read_inventory(None) or {}).get("pools") or {}
    for m in ms:
        st = m.get("status")
        if st == "done":
            continue
        if st == "running":
            code = code or 2
            sys.stderr.write(state.redact(f"{m['job']} running (wait timed out)") + "\n")
            continue
        line = f"{m.get('job')} {st} {m.get('pool')} {m.get('cli')}"
        if st == "limit":
            until = (pools.get(m.get("pool")) or {}).get("exhausted_until")
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(until)) if until else "its next reset"
            line += f"; pool exhausted until {when}; pick the next lane"
        if m.get("reason"):
            line += f"; {m['reason']}"
        if m.get("note"):
            line += f"; {m['note']}"
        if st == "partial":
            line += f"; the run failed after editing, worktree kept at {m.get('worktree')}; review or resume it"
        sys.stderr.write(state.redact(line) + "\n")
        code = 6
    return code


def cmd_wait(args):
    ms = runner.wait_jobs(args.ids, args.timeout)
    if args.field:  # one value from each job's answer.json (the brief's OUTPUT block), not the whole answer
        vals = []
        for m in ms:
            f = state.job_dir(m["job"]) / "answer.json" if m.get("status") != "unknown" else None
            try:
                vals.append(results.field(json.loads(f.read_text()), args.field))
            except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
                vals.append(None)
                print(state.redact(f"lanes: {m['job']}: no {args.field} in answer.json ({e})"), file=sys.stderr)
        emit(args, vals, [v if isinstance(v, str) else json.dumps(v, indent=1) for v in vals])
    else:
        emit(args, ms, [status_line(m) if m.get("status") != "unknown" else f"{m['job']} unknown" for m in ms])
    code = verdict(ms)
    if code:
        raise SystemExit(code)


def _jobs_dir():
    return state.CACHE_DIR() / "jobs"


def _running(job_id=None):
    """Running jobs (wrapper alive), or the one named; an unknown or finished id is a usage error.
    Refused inside a lane: a worker must not freeze or list its own or other lanes' processes."""
    runner.refuse_nested()
    jobs = procs.running_jobs(_jobs_dir())
    if job_id is None:
        return jobs
    found = [m for m in jobs if m["job"] == runner._jid(job_id)]
    if not found:
        runner._die(2, f"{job_id} is not a running job")
    return found


def cmd_ps(args):
    jobs = _running()
    lines = []
    for m in jobs:
        tree = m.get("procs") or []
        cpu = sum(p.get("cpu_s") or 0 for p in tree)
        lines.append(f"{m['job']}  {'paused' if m['paused'] else 'running'}  {m.get('pool')} {m.get('cli')} "
                     f"{m.get('model')}  {m.get('mode')}  {len(tree)} proc(s)  cpu {cpu:.0f}s  "
                     f"{int(time.time() - m.get('started', time.time()))}s")
        lines += [f"    {p['pid']:>7}  {p.get('name')}  cpu {p.get('cpu_s') or 0:.1f}s" for p in tree]
    emit(args, jobs, lines or ["no running lanes"])


def _pause(ids, on):
    done = []
    for m in [x for i in ids for x in _running(i)] if ids else _running():
        jd = _jobs_dir() / m["job"]
        try:
            if on:
                st = procs.pause_job(jd, m)
                done.append({"job": m["job"], "paused": True, "pids": st.get("pids", [])})
            else:
                total = procs.resume_job(jd)
                done.append({"job": m["job"], "paused": False, "paused_total_s": round(total, 1)})
        except ValueError as e:
            print(state.redact(f"lanes: {m['job']}: {e}"), file=sys.stderr)
    return done


def cmd_pause(args):
    done = _pause(args.ids, True)
    emit(args, done, [f"{d['job']} paused ({len(d['pids'])} process(es)); the timeout clock stops until "
                      f"`lanes unpause {d['job']}`" for d in done] or ["nothing to pause"])


def cmd_unpause(args):
    done = _pause(args.ids, False)
    emit(args, done, [f"{d['job']} running again (paused {d['paused_total_s']}s in all)" for d in done]
         or ["nothing to unpause"])


def cmd_quiesce(args):
    """Freeze every running lane (a measurement or a game run needs the CPU); `lanes unquiesce` thaws them."""
    done = _pause([], True)
    emit(args, done, [f"paused {len(done)} lane(s): " + ", ".join(d["job"] for d in done)] if done
         else ["no running lanes"])


def cmd_unquiesce(args):
    done = _pause([], False)
    emit(args, done, [f"resumed {len(done)} lane(s)"] if done else ["no running lanes"])


def _all_metas():
    ms = []
    for f in sorted(_jobs_dir().glob("*/meta.json")):
        try:
            ms.append(runner._reap(json.loads(compat.read_text(f))))
        except (OSError, ValueError, KeyError):
            continue
    return ms


def cmd_gc(args):
    """Remove lane worktrees whose branch is merged (and, with --unmerged, the rest), and fill in the ledger
    outcome they imply where it is still unmarked: merged = used, removed unmerged = wasted."""
    runner.refuse_nested()
    metas = _all_metas()
    if args.ids:  # only these worktrees (the first job's id, as `run`/`wait` print it in worktree=...)
        fold = (lambda x: x.casefold()) if os.name == "nt" or sys.platform == "darwin" else (lambda x: x)
        wanted = {fold(runner._jid(i)) for i in args.ids}
        named = [m for m in metas if isinstance(m.get("worktree"), str) and fold(Path(m["worktree"]).name) in wanted]
        # every job that shares a named worktree comes along, so a running resume keeps it
        paths = {fold(str(Path(m["worktree"]).resolve())) for m in named}
        metas = [m for m in metas if isinstance(m.get("worktree"), str)
                 and fold(str(Path(m["worktree"]).resolve())) in paths]
    acts = worktrees.gc(state.CACHE_DIR(), metas, target=args.target, unmerged=args.unmerged,
                        dry_run=args.dry_run)
    marked = 0
    if not args.dry_run:
        rows = {r.get("job"): r for r in state.read_ledger()}
        for a in acts:
            if not a.get("outcome") or a.get("error") or not str(a.get("action", "")).startswith("removed"):
                continue
            for j in a.get("jobs") or []:
                if j in rows and not rows[j].get("outcome"):
                    state.update_ledger(j, outcome=a["outcome"])
                    marked += 1
    emit(args, {"worktrees": acts, "marked": marked},
         [f"{a.get('action')}  {a.get('branch')}  jobs={','.join(a.get('jobs') or [])}"
          + (f"  outcome={a['outcome']}" if a.get("outcome") and a.get("action") != "kept" else "")
          + (f"  error={a['error']}" if a.get("error") else "") for a in acts]
         + ([f"(dry run: nothing removed)"] if args.dry_run else [f"ledger rows marked: {marked}"]))


def cmd_sync(args):
    """Merge a branch (default: what the main checkout has checked out) into a lane's worktree, e.g. after main
    moved while the lane ran. Conflicts are aborted and listed; nothing is left half-merged."""
    runner.refuse_nested()
    wt = state.CACHE_DIR() / "worktrees" / runner._jid(args.id)
    if not wt.is_dir():
        runner._die(2, f"unknown worktree: {args.id}")
    metas = [m for m in _all_metas() if m.get("worktree") and Path(m["worktree"]) == wt]
    if any(m.get("status") == "running" for m in metas):
        runner._die(2, f"a job is still running in {args.id}")
    first = next((m for m in metas if m.get("job") == args.id), metas[0] if metas else {})
    untrusted = [d for m in metas for d in (m.get("add_dirs") or [])]
    try:
        onto = args.onto or worktrees.main_branch(wt, gitdir=first.get("gitdir"), repo=first.get("repo"),
                                                  untrusted=untrusted)
    except OSError as e:
        runner._die(2, f"lanes sync: {e}")
    r = worktrees.sync(wt, onto, gitdir=first.get("gitdir"), untrusted=untrusted)
    emit(args, r, [f"{args.id} synced, head {str(r.get('head'))[:12]}" if r.get("ok")
                   else f"{args.id} not synced: {r.get('error')}"
                   + (f" ({', '.join(r['conflicts'])})" if r.get("conflicts") else "")])
    if not r.get("ok"):
        raise SystemExit(6)


def cmd_mark(args):
    runner.mark(args.id, args.outcome)
    emit(args, {"job": args.id, "outcome": args.outcome}, [f"{args.id} {args.outcome}"])


def parse_since(s):
    if s is None:
        return None
    if s[-1:] in "dh" and s[:-1].isdigit():
        return time.time() - int(s[:-1]) * (86400 if s[-1] == "d" else 3600)
    try:
        return float(s)
    except ValueError:
        runner._die(2, f"bad --since: {s}")


def cmd_ledger(args):
    rows = runner.ledger(parse_since(args.since))
    by_pool, by_out = {}, {}
    for r in rows:
        by_pool[r.get("pool") or "?"] = by_pool.get(r.get("pool") or "?", 0) + 1
        by_out[r.get("outcome") or "unmarked"] = by_out.get(r.get("outcome") or "unmarked", 0) + 1
    emit(args, {"jobs": len(rows), "by_pool": by_pool, "by_outcome": by_out},
         [f"jobs {len(rows)}"] + [f"pool {k} {v}" for k, v in sorted(by_pool.items())]
         + [f"outcome {k} {v}" for k, v in sorted(by_out.items())])
    if by_out.get("unmarked"):
        print(f"lanes: {by_out['unmarked']} job(s) unmarked; `lanes gc --dry-run` shows the outcomes merged and "
              f"removed worktrees imply, `lanes mark <id> used|reworked|wasted` sets one", file=sys.stderr)


def cmd_selftest(args):
    adapters = runner.load_adapters()
    rows = selftest.selftest(adapters, args.live)
    emit(args, rows, [f"{r['cli']}  {r['status']}  {r['version']}"
                      + (f"  (verified {r['verified_version']})" if r["version"] and r["version"] not in str(r["verified_version"]) else "")
                      + (f"  missing {','.join(r['flags_missing'])}" if r["flags_missing"] else "") for r in rows])
    if selftest.failed(rows, adapters):
        raise SystemExit(5)


def cmd_install(args):
    acts = selftest.install(REPO, args.bin_only, args.dry_run)
    if not args.bin_only:
        acts.append("Optional cross-provider audit is off by default. See lanes audit --help before sharing data.")
    emit(args, acts, acts)


def cmd_update(args):
    rc = selftest.update(REPO)
    if rc:
        raise SystemExit(rc)
    cmd_selftest(argparse.Namespace(live=False, json=args.json))


def cmd_exec(args):
    runner.exec_job(args.id)


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="lanes", epilog="exit codes: 0 ok, 2 usage/environment error or wait timeout, 3 nested, "
        "4 approval needed, 5 selftest failure, 6 job failed/limit/partial/no_changes")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        s = sub.add_parser(name, **kw)
        s.add_argument("--json", action="store_true")
        s.set_defaults(fn=fn)
        return s

    s = add("discover", cmd_discover)
    s.add_argument("--refresh", action="store_true")
    s.add_argument("--probe", action="store_true")
    s = add("unmapped", cmd_unmapped, help="models a pool lists that no capabilities rule covers, with a report link")
    s.add_argument("--ack", action="store_true", help="mark the listed models as asked about")
    s = add("pick", cmd_pick)
    s.add_argument("--tier", required=True, choices=["T0", "T1", "T2"])
    s.add_argument("--kind", required=True, choices=["read", "write", "review"])
    s.add_argument("--task")
    s.add_argument("--needs-shell", action="store_true")
    s.add_argument("--author-pool")
    s.add_argument("--from", dest="from_pool")
    s.add_argument("--n", type=int, default=3)
    s = add("run", cmd_run)
    s.add_argument("--pool", required=True)
    s.add_argument("--cli", required=True)
    s.add_argument("--provider")
    s.add_argument("--model", required=True)
    s.add_argument("--effort", required=True)
    s.add_argument("--mode", required=True, choices=["read", "write", "write_shell"])
    s.add_argument("--prompt-file", required=True)
    s.add_argument("--bg", action="store_true")
    s.add_argument("--worktree", action="store_true")
    s.add_argument("--resume")
    s.add_argument("--add-dir", action="append", default=[], metavar="PATH",
                   help="also let the worker use this directory (repeatable); codex write: writable, agy: readable")
    s.add_argument("--allow-spend", action="store_true")
    s.add_argument("--allow-self", action="store_true")
    s.add_argument("--from", dest="from_pool", metavar="POOL|none",
                   help="the pool your own harness bills against (or none); needed when it cannot be detected")
    s.add_argument("--timeout", type=int, default=None,
                   help="seconds (default: config timeouts[cli:kind|cli|kind], else 1800); paused time not counted")
    s.add_argument("--commit", action="store_true",
                   help="write jobs: when the job ends done, lanes commits the worktree itself (hooks off)")
    s.add_argument("--commit-message", metavar="MSG", help="commit message for --commit (implies --commit)")
    s.add_argument("--priority", choices=["below-normal"], help="run the CLI and its children at lower priority")
    s.add_argument("--tier")
    s.add_argument("--kind")
    s.add_argument("--task")
    s = add("wait", cmd_wait)
    s.add_argument("ids", nargs="+")
    s.add_argument("--timeout", type=int, default=1800)
    s.add_argument("--field", metavar="PATH", help="print this dotted path from each job's answer.json instead")
    add("ps", cmd_ps, help="running lanes and their process trees")
    s = add("pause", cmd_pause, help="freeze running lanes' process trees (all when no id); timeout clock stops")
    s.add_argument("ids", nargs="*")
    s = add("unpause", cmd_unpause, help="thaw paused lanes (all when no id)")
    s.add_argument("ids", nargs="*")
    add("quiesce", cmd_quiesce, help="pause every running lane")
    add("unquiesce", cmd_unquiesce, help="unpause every lane")
    s = add("gc", cmd_gc, help="remove merged lane worktrees and mark their jobs used")
    s.add_argument("ids", nargs="*", help="only these worktree ids (default: every lane worktree in the cache)")
    s.add_argument("--target", help="branch they must be merged into (default: the main checkout's branch)")
    s.add_argument("--unmerged", action="store_true", help="also remove unmerged finished worktrees (marked wasted)")
    s.add_argument("--dry-run", action="store_true")
    s = add("sync", cmd_sync, help="merge the main checkout's branch (or --onto REF) into a lane's worktree")
    s.add_argument("id", help="worktree id (the first job's id)")
    s.add_argument("--onto")
    s = add("mark", cmd_mark)
    s.add_argument("id")
    s.add_argument("outcome", choices=["used", "reworked", "wasted"])
    s = add("ledger", cmd_ledger)
    s.add_argument("--since")
    s = add("selftest", cmd_selftest)
    s.add_argument("--live", action="store_true")
    s = add("install", cmd_install)
    s.add_argument("--bin-only", action="store_true")
    s.add_argument("--dry-run", action="store_true")
    add("update", cmd_update)
    s = sub.add_parser("_exec")
    s.add_argument("id")
    s.set_defaults(fn=cmd_exec, json=False)
    from lanelib import audit_cli
    audit_cli.register(sub)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
