"""Direct user controls for optional Lanes audits. No natural-language routing decisions."""
import json
import os
import secrets
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import audit, state


def register(sub):
    parser = sub.add_parser("audit", help="optional independent review of Claude Code or Codex turns",
                            description="Off by default. Enable one direction in a folder or globally. "
                            "Selected prompts and answers go to the other subscription and are cached locally.")
    commands = parser.add_subparsers(dest="operation", required=True)

    def action(name, help_text):
        p = commands.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(fn=command)
        p.add_argument("--json", action="store_true")
        return p

    on = action("on", "Share matching turns from this folder with the opposite subscription. "
                "Marked mode requires [audit] at the start. [no-audit] skips a turn.")
    on.add_argument("--from", dest="source", choices=audit.POOLS, required=True)
    on.add_argument("--reviewer", choices=audit.POOLS, help="default: the other CLI")
    on.add_argument("--mode", choices=["marked", "all"], default="marked", help="default: marked")
    on.add_argument("--phase", choices=["both", "final"], default="both",
                    help="both: concurrent requirements check and final review; final: one review at Stop")
    on.add_argument("--diff", action="store_true", help="also share the tracked Git diff from a clean root")
    off = action("off", "Disable future audits in this folder (both directions unless --from is given)")
    off.add_argument("--from", dest="source", choices=audit.POOLS)
    for p in (on, off):
        p.add_argument("--global", dest="globally", action="store_true",
                       help="change the default for all folders, preserving folder overrides")
    action("status", "Show this folder's routes and Codex hook registration")
    action("list", "List recent reviews for this folder, without prompt text")
    action("watch", "Print new review results in this terminal until Ctrl+C (no model calls)")
    show = action("show", "Show review evidence and findings (default: most recent in this folder)")
    show.add_argument("id", nargs="?")
    show.add_argument("--input", action="store_true", help="also show the locally captured prompt and result")
    hooks = action("hooks", "Preview Codex user hooks. Use --install to merge them, then review in /hooks.")
    g = hooks.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true")
    g.add_argument("--remove", action="store_true")


def _codex_path():
    return Path(os.getenv("CODEX_HOME") or "~/.codex").expanduser() / "hooks.json"


def _group(event):
    path = Path(__file__).resolve().parents[2] / "hooks" / "lanes_hook.py"
    cmd = [sys.executable, "-I", "-X", "utf8", str(path), "audit-codex"]
    if os.name == "nt":
        if any(c in "".join(cmd) for c in '&|^%!"<>\r\n'):
            raise ValueError("unsupported shell character in Windows hook path")
        command = subprocess.list2cmdline(cmd)
    else:
        command = shlex.join(cmd)
    return {"hooks": [{"type": "command", "command": command, "timeout": 3 if event == "Interrupt" else 10}]}


def _codex_hooks(install=False, remove=False):
    path = _codex_path()
    obj = audit.load(path) if path.exists() else {}
    groups = obj.setdefault("hooks", {})
    expected = {event: _group(event) for event in audit.EVENTS}
    for name, group in expected.items():
        current = groups.get(name, [])
        if not isinstance(current, list):
            raise ValueError("invalid Codex hook group")
        if install and group not in current:
            groups[name] = current + [group]
        if remove and group in current:
            groups[name] = [g for g in current if g != group]
            if not groups[name]:
                del groups[name]
    if install or (remove and path.exists()):
        audit.save(path, obj)
    return {"path": str(path), "registered": all(g in groups.get(n, []) for n, g in expected.items()),
            "hooks": {name: [group] for name, group in expected.items()}}


def _configure(args, cwd):
    try:
        cfg = state.read_settings()
    except FileNotFoundError:
        cfg = {}
    routes = cfg.setdefault("audit", {})
    if args.globally:
        cwd = "*"
    local = routes.setdefault(cwd, {})
    if not isinstance(local, dict):
        raise ValueError("invalid audit settings")
    if args.operation == "on":
        if args.globally and args.diff:
            raise ValueError("--diff requires a folder-specific route")
        other = audit.OTHER[args.source]
        if args.reviewer and args.reviewer != other:
            raise ValueError("the review must use the other provider")
        local[args.source] = {"reviewer": other, "phase": args.phase, "mode": args.mode, "diff": args.diff,
                              "revision": secrets.token_hex(8)}
    else:
        for source in ([args.source] if args.source else audit.POOLS):
            if not args.globally and routes.get("*", {}).get(source):
                local[source] = False
            else:
                local.pop(source, None)
    if not local:
        del routes[cwd]
    if not routes:
        cfg.pop("audit")
    audit.save(state.CONFIG_PATH(), cfg)


def _status(cwd):
    routes = {s: cfg for s in audit.POOLS if (cfg := audit.route(cwd, s))}
    defaults = {s: cfg for s in audit.POOLS if (cfg := audit.route("*", s))}
    try:
        registered = _codex_hooks()["registered"]
    except (OSError, ValueError, AttributeError, TypeError):
        registered = False
    lines = [f"{cwd}  audit {'on' if routes else 'off'}"]
    for source, row in defaults.items():
        scope = "active here" if routes.get(source) == row else "overridden here"
        lines.append(f"global {source} -> {row['reviewer']}  {row['mode']}  {row['phase']}  ({scope})")
    for source, row in routes.items():
        fields = "prompt + final text" + (" + tracked Git diff" if row["diff"] else "")
        lines.append(f"{source} -> {row['reviewer']}  {row['mode']}  {row['phase']}  shares {fields}")
    if routes:
        lines.append("Uses the reviewer's subscription. Local inputs and reports persist. "
                     "[no-audit] skips one prompt. Run lanes audit watch or lanes audit show.")
        if "claude" in routes:
            lines.append("Claude Code: reload the lanes plugin and check /hooks.")
        if "codex" in routes:
            lines.append("Codex: " + ("registered. " if registered else "run lanes audit hooks --install. ")
                         + "Review and trust these commands in /hooks.")
    return dict(project=cwd, routes=routes, global_routes=defaults, codex_hooks_registered=registered), lines


def _reports(args, cwd):
    def items():
        if args.operation == "show" and args.id:
            return [audit.record(args.id)]
        return (p.parent for p in audit.root().glob("*/request.json") if audit.KEY.fullmatch(p.parent.name))
    rows = []
    for path in items():
        if not (path / "request.json").is_file():
            continue
        data = audit.load(path / "request.json")
        if data["cwd"] != cwd:
            continue
        rows.append((data["ts"], path, data))
    rows.sort(reverse=True)
    detail = args.operation == "show"
    if detail and not rows:
        raise ValueError("no matching audit for this directory")
    out, lines = [], []
    for ts, path, request in rows[:1 if detail else 20]:
        row = {"id": path.name, "ts": ts, "source": request["source"], "reviewer": request["config"]["reviewer"]}
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        lines.append(f"{path.name}  {stamp}  {row['source']} -> {row['reviewer']}")
        if (path / "cancelled.json").exists():
            row["cancelled"] = audit.load(path / "cancelled.json")["reason"]
            lines.append("  interrupted: " + row["cancelled"])
        if detail:
            result = audit.load(path / "result.json") if (path / "result.json").exists() else {}
            row["scope"] = result.get("scope", "prompt only")
            lines.append("  " + row["scope"])
            if args.input:
                row["input"] = {"prompt": request["prompt"], **result}
                lines.append(json.dumps(row["input"], ensure_ascii=False))
        for phase in ("intent", "final"):
            log = path / (phase + ".json")
            if not log.is_file():
                if phase == "final" and "cancelled" not in row:
                    lines.append("  final: no review yet")
                continue
            entry = audit.load(log)
            if entry["status"] in ("queued", "running") and time.time() - entry["ts"] > 600:
                entry.update(status="unconfirmed", reason="no completion received")
            if not detail:
                entry.pop("report", None)
            row[phase] = entry
            lines.append(f"  {phase}: " + "  ".join(str(entry[k]) for k in
                         ("status", "model", "effort", "job", "reason") if entry.get(k)))
            if entry.get("report"):
                lines.append(entry["report"])
        out.append(row)
    return (out[0] if detail else out), lines or ["No audits in this directory."]


def _display(obj, lines, as_json):
    if as_json:
        print(json.dumps(obj), flush=True)
    else:
        for line in lines:
            print("".join(ch for ch in state.redact(line) if ch.isprintable() or ch in "\n\t"), flush=True)


def _watch(cwd, as_json):
    """Watch only the local cache. Never feed a review back to the author."""
    start = time.time_ns()
    seen = {}
    if not as_json:
        print("Watching this folder for new results. Ctrl+C stops the display, not the audit.", flush=True)
    try:
        while True:
            for path in audit.root().glob("*/*.json"):
                if path.stem not in ("intent", "final", "cancelled") or not audit.KEY.fullmatch(path.parent.name):
                    continue
                mtime = path.stat().st_mtime_ns
                if mtime < start or mtime == seen.get(path):
                    continue
                seen[path] = mtime
                request = audit.load(path.parent / "request.json")
                if request["cwd"] != cwd:
                    continue
                entry = audit.load(path)
                if entry.get("status") in ("queued", "running"):
                    continue
                key, phase = path.parent.name, path.stem
                status = entry.get("status", "interrupted")
                name = entry.get("model", request["config"]["reviewer"])
                lines = [f"{key}  {phase}  {name}  {status}", entry.get("report") or entry.get("reason", "")]
                _display({"id": key, "phase": phase, **entry}, lines, as_json)
            time.sleep(1)
    except KeyboardInterrupt:
        return


def command(args):
    try:
        cwd = audit.project(os.getcwd())
        if args.operation == "watch":
            return _watch(cwd, args.json)
        if args.operation in ("on", "off", "hooks") and os.environ.get("LANES_DEPTH"):
            raise ValueError("audit controls are unavailable in a lane")
        if args.operation in ("on", "off"):
            _configure(args, cwd)
        if args.operation == "hooks":
            obj = _codex_hooks(args.install, args.remove)
            lines = [json.dumps(obj, indent=2), "Review any new commands in Codex /hooks before use."]
        elif args.operation in ("list", "show"):
            obj, lines = _reports(args, cwd)
        else:
            obj, lines = _status(cwd)
        _display(obj, lines, args.json)
    except (OSError, TypeError, ValueError, AttributeError, KeyError) as exc:
        print("lanes audit: " + state.redact(str(exc)), file=sys.stderr)
        raise SystemExit(2)
