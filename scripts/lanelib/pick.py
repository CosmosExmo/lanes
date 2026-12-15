"""Ranking: which lane should take this job. Use quota before it expires, keep long jobs off
tail-end pools, never auto-spend, keep reviews off the author's pool. Stdlib only."""
import fnmatch
import json
import re
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlencode

from .quota import Window, effective_used, pace  # noqa: F401  (Window re-exported for callers)

EFFORT = {"T0": "low", "T1": "medium", "T2": "high"}
DEFAULT_COST = {"5h": {"S": 3, "M": 8, "L": 20},
                "weekly": {"S": 0.5, "M": 1.5, "L": 4},
                "monthly": {"S": 0.2, "M": 0.6, "L": 1.5}}
APPROVAL_STATUS = ("api_billing", "logged_in_unverified")  # listed only when billing is api/unknown
DEAD = ("not_installed", "adapter_broken", "not_logged_in")
EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh)$")
REPO_DIR = Path(__file__).resolve().parents[2]
ISSUE_TEMPLATE = "unmapped-model.yml"


def load_caps():
    return json.loads((REPO_DIR / "capabilities.json").read_text())


def base(model):
    """The model without an effort suffix (agy and cursor list one slug per effort)."""
    return EFFORT_SUFFIX.sub("", model)


PRERELEASE = {"preview", "exp", "experimental", "alpha", "beta", "rc"}


def version_key(model):
    """Newer first when compared with max(): the version numbers in the slug, then a stable model over a
    prerelease of the same version, then the plain name over a longer variant (gpt-6.2-sol > gpt-6-sol >
    gpt-5.6-sol; claude-sonnet-5-5 > claude-sonnet-5; x-4-flash > x-4-flash-preview-09-2026). Numbers of four or
    more digits start a date or snapshot (gpt-5-2025-08-07, claude-opus-4-5-20251101): nothing from there on
    counts, and nothing after a prerelease word does either."""
    b = base(model)
    nums, pre = [], False
    for tok in re.split(r"[-_]", b):
        if tok.lower() in PRERELEASE:
            pre = True
            break
        found = re.findall(r"\d+", tok)
        if any(len(n) >= 4 for n in found):
            break
        nums += [int(n) for n in found]
    return tuple(nums), not pre, -len(b)


def pool_rules(entries, pool_id):
    return [c for c in entries if c["pool"] == pool_id]


def owner(model, rules):
    """A model belongs to the first rule (file order) whose pattern matches it, and only to that rule: a broad
    family rule never picks up a model an earlier, narrower rule claimed. A rule with no tiers claims models
    so they are never routed and never reported as unmapped (legacy, gated or non-chat slugs)."""
    return next((r for r in rules if fnmatch.fnmatch(model, r["pattern"])), None)


def choose(hits, models, effort, suffix_style):
    """Newest model among a rule's hits; with an effort-suffix CLI, that model's slug for this effort."""
    b = base(max(hits, key=version_key))
    if suffix_style:
        if f"{b}-{effort}" in models:
            return f"{b}-{effort}"
        if any(m != b and base(m) == b for m in hits):
            # the newest model comes in other efforts only: an older model at this effort, not a costlier effort
            with_eff = [m for m in hits if f"{base(m)}-{effort}" in models]
            if with_eff:
                return f"{base(max(with_eff, key=version_key))}-{effort}"
    return b if b in models else next(m for m in hits if base(m) == b)


@dataclass
class Request:
    tier: str
    kind: str  # read | write | review
    task: str
    needs_shell: bool = False
    author_pool: str = None
    from_pool: str = None
    n: int = 3


@dataclass
class Candidate:
    pool: str
    cli: str  # "native" = the caller's own pool
    provider: str
    model: str
    effort: str
    fits: bool
    urgency: float
    brake: bool
    needs_approval: bool
    est_cost: dict
    reason: str

    def to_dict(self):
        return asdict(self)


def size_class(tier, kind):
    if tier == "T0" or (kind == "review" and tier == "T1"):
        return "S"
    return "L" if kind == "write" else "M"


def estimate_cost(pool, tier, kind, window, ledger):
    rows = [r["delta"][window] for r in ledger
            if r.get("pool") == pool and r.get("tier") == tier and r.get("kind") == kind
            and isinstance(r.get("delta"), dict) and window in r["delta"]
            and isinstance(r["delta"][window], (int, float)) and not isinstance(r["delta"][window], bool)
            and r["delta"][window] >= 0]
    if len(rows) >= 3:
        return statistics.median(rows[-10:])
    return DEFAULT_COST.get(window, DEFAULT_COST["weekly"])[size_class(tier, kind)]


def _is_candidate(p):
    if p.status in ("usable", "quota_unknown"):
        return True
    return p.status in APPROVAL_STATUS and p.billing in ("api", "unknown")


def _lane(p, entries, adapters, cfg, req):
    """First rule for this tier (file order: cheap->expensive) x access entry (official CLI first) that owns a
    discovered model and passes the shell check -> (cap, access, model): the newest model of that rule."""
    access = p.access or [{"cli": p.cli, "provider": None, "models": p.models}]
    rules = pool_rules(entries, p.id)
    for cap in rules:
        if req.tier not in cap["tiers"]:
            continue
        for acc in access:
            hits = [m for m in acc["models"] if owner(m, rules) is cap]
            if not hits:
                continue
            ad = adapters.get(acc["cli"], {})
            if req.needs_shell and not (ad.get("can_shell") or (acc["cli"] == "agy" and cfg.get("agy_allow_shell"))):
                continue
            style, eff = ad.get("effort_style"), EFFORT[req.tier]
            model = choose(hits, acc["models"], eff, style == "model_suffix")
            return cap, acc, model, ("" if style == "none" else eff)
    return None


def cheapest_model(acc, rules, effort="low"):
    """The newest model of the cheapest rule that owns any of this access entry's models, with the effort slug
    when the CLI lists one (probes use it), or None when no rule routes any of them."""
    for cap in rules:
        hits = [m for m in acc["models"] if cap["tiers"] and owner(m, rules) is cap]
        if hits:
            return choose(hits, acc["models"], effort, True)
    return None


def unmapped(pools, caps):
    """Models a live pool lists that no rule of that pool claims, so they are never routed:
    [{pool, cli, provider, model}] with effort suffixes folded. Only the lists of the CLI the pool's rules name
    count (codex for chatgpt, pi for xai, ...): a router such as opencode lists its provider's whole catalog,
    much of which the subscription does not serve. Pools without any rule (api:*, unknown:*) are skipped: they
    are not routed by model at all."""
    out = {}
    for p in pools.values():
        rules = pool_rules(caps["models"], p.id)
        if p.status in DEAD or not rules:
            continue
        clis = {r.get("cli") for r in rules}
        for acc in p.access or [{"cli": p.cli, "provider": None, "models": p.models}]:
            if acc["cli"] not in clis:
                continue
            for m in acc["models"]:
                if owner(m, rules) is None:
                    out.setdefault((p.id, base(m)), {"pool": p.id, "cli": acc["cli"],
                                                     "provider": acc.get("provider"), "model": base(m)})
    return [out[k] for k in sorted(out)]


def ack_key(u):
    return f"{u['pool']} {u['model']}"


def issue_url(items, version):
    """Prefilled new-issue link on the lanes repo (issue form fields `models` and `version`). Only pool,
    CLI and model names go into it: no quota, paths or prompts."""
    try:
        repo = json.loads((REPO_DIR / ".claude-plugin" / "plugin.json").read_text())["repository"].rstrip("/")
    except (OSError, ValueError, KeyError, AttributeError):
        repo = "https://github.com/CosmosExmo/lanes"
    names = sorted({u["model"] for u in items})
    title = "Unmapped model: " + ", ".join(names[:3]) + (f" (+{len(names) - 3})" if len(names) > 3 else "")
    models = "\n".join(f"{u['model']} (pool {u['pool']}, via {u['cli']}"
                        + (f"/{u['provider']}" if u.get("provider") else "") + ")" for u in items)
    return f"{repo}/issues/new?" + urlencode({"template": ISSUE_TEMPLATE, "title": title,
                                              "models": models, "version": version})


def rank(pools, caps, adapters, cfg, req, ledger, now):
    size = size_class(req.tier, req.kind)
    task = req.task.lower()
    out = []
    for p in pools.values():
        if not _is_candidate(p) or (p.id == req.author_pool and req.kind == "review"):
            continue
        lane = _lane(p, caps["models"], adapters, cfg, req)
        if lane is None:
            continue
        cap, acc, model, effort = lane
        native = p.id == req.from_pool
        # a model-scoped window (weekly:fable) only constrains that model
        scoped = [w for w in p.windows if ":" not in w.name or w.name.split(":", 1)[1] in model]
        # a window whose reset already passed is stale (its replacement is unread), not "0% used": treat as unknown
        ws = [w for w in scoped if w.resets_at > now]
        stale = len(ws) < len(scoped)
        hrs = {w.name: max((w.resets_at - now) / 3600, 0) for w in ws}
        cost = {w.name: estimate_cost(p.id, req.tier, req.kind, w.name, ledger) for w in ws}
        rem = {w.name: 100 - effective_used(w, now)
               - (cfg["orchestrator_reserve_pct"] * hrs[w.name] / (w.length_min / 60) if native else 0)
               for w in ws}
        fits = all(rem[n] >= cost[n] for n in rem)
        urgency, brake, reason = 0.0, False, f"{p.id} quota unknown"
        if stale and not ws:
            reason += " (stale: cached window already reset)"
        if ws:
            urg = {w.name: rem[w.name] / max(hrs[w.name], 0.25) for w in ws}
            long = max(ws, key=lambda w: w.length_min)
            pc = pace(long, now)
            urgency = urg[long.name] if pc > 1 else max(urg.values())
            brake = pc > 1 and size in ("M", "L")
            reason = (f"{p.id} {long.name} {effective_used(long, now):.0f}% used, resets in "
                      f"{hrs[long.name] / 24:.1f}d, pace {pc:.1f}, est {cost[long.name]:g}%"
                      + (", stale window ignored" if stale else ""))
        needs_approval = p.billing in ("api", "unknown") or (p.overage and not fits)
        if needs_approval:
            reason += ", needs approval"
        if not fits:
            continue
        out.append((needs_approval, brake, -sum(s in task for s in cap.get("strengths", [])), -urgency,
                    Candidate(p.id, "native" if native else acc["cli"], None if native else acc.get("provider"),
                              model, effort, fits, urgency, brake, needs_approval, cost, reason)))
    out.sort(key=lambda t: t[:4])
    return [t[4] for t in out[:req.n]]
