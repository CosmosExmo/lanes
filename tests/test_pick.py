import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from lanelib import discover, pick
from lanelib.discover import Pool
from lanelib.pick import Request
from _platform import zone  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import _platform  # noqa: E402
ADAPTERS = json.loads((ROOT / "adapters.json").read_text())
CAPS = {"models": [
    {"pattern": "gpt-6-luna", "pool": "chatgpt", "tiers": ["T0", "T1"], "strengths": []},
    {"pattern": "sonnet", "pool": "anthropic", "cli": "claude", "tiers": ["T0", "T1", "T2"], "strengths": ["code"]},
    {"pattern": "gemini-4-*", "pool": "google:gemini", "cli": "agy", "tiers": ["T0", "T1"], "strengths": []},
    {"pattern": "composer-2.5*", "pool": "cursor", "cli": "cursor", "tiers": ["T0", "T1"], "strengths": []},
]}
CFG = {"orchestrator_reserve_pct": 3, "agy_allow_shell": False}
NOW = 1_800_000_000.0
H = 3600.0
WEEK = 10080


def W(used, resets_in_h, length=WEEK, name="weekly"):
    return pick.Window(name, used, NOW + resets_in_h * H, length)


def pool(pid="chatgpt", windows=(), cli="codex", models=("gpt-6-luna",), status="usable",
         billing="subscription", overage=False, provider=None):
    return Pool(pid, cli, status, billing, overage, list(windows), list(models), "", NOW,
                [{"cli": cli, "provider": provider, "models": list(models)}])


def rank(pools, req=None, ledger=(), cfg=CFG):
    req = req or Request("T0", "read", "x")
    return pick.rank({p.id: p for p in pools}, CAPS, ADAPTERS, cfg, req, list(ledger), NOW)


class PickCase(unittest.TestCase):
    def test_soon_reset_pool_first(self):
        a = pool("chatgpt", [W(60, 1)])
        b = pool("anthropic", [W(40, 6 * 24)], cli="claude", models=("sonnet",))
        self.assertEqual([c.pool for c in rank([b, a])], ["chatgpt", "anthropic"])

    def test_tail_takes_only_small_jobs(self):
        p = pool(windows=[W(98, 72)])
        self.assertEqual(len(rank([p], Request("T0", "read", "x"))), 1)
        self.assertEqual(rank([p], Request("T1", "write", "x")), [])

    def test_weekly_brake_on_long_jobs(self):
        p = pool(windows=[W(65, WEEK / 60 / 2)])  # half elapsed, 65% used -> pace 1.3
        self.assertTrue(rank([p], Request("T1", "write", "x"))[0].brake)
        self.assertFalse(rank([p], Request("T0", "read", "x"))[0].brake)

    def test_review_excludes_author_pool(self):
        ps = [pool("chatgpt", [W(10, 100)]), pool("anthropic", [W(10, 100)], cli="claude", models=("sonnet",))]
        got = rank(ps, Request("T1", "review", "x", author_pool="chatgpt"))
        self.assertEqual([c.pool for c in got], ["anthropic"])

    def test_own_pool_is_native_with_reserve(self):
        req = Request("T0", "read", "x", from_pool="chatgpt")
        c = rank([pool(windows=[W(50, WEEK / 60 / 2)])], req)[0]
        self.assertEqual((c.cli, c.provider), ("native", None))
        # 98.5% used: 1.5 left fits for a foreign caller, but native keeps 1.5% (3% * half window)
        tail = pool(windows=[W(98.5, WEEK / 60 / 2)])
        self.assertEqual(len(rank([tail], Request("T0", "read", "x"))), 1)
        self.assertEqual(rank([tail], req), [])

    def test_api_billing_needs_approval(self):
        free = pool("chatgpt", [W(90, 100)])
        api = pool("anthropic", [], cli="claude", models=("sonnet",), status="api_billing", billing="api")
        got = rank([api, free])
        self.assertEqual([(c.pool, c.needs_approval) for c in got], [("chatgpt", False), ("anthropic", True)])

    def test_unverified_subscription_is_not_a_candidate(self):
        p = pool(status="logged_in_unverified", billing="subscription")
        self.assertEqual(rank([p]), [])
        p = pool(status="logged_in_unverified", billing="unknown")
        self.assertTrue(rank([p])[0].needs_approval)

    def test_overage_pool_never_listed_when_cost_exceeds_remaining(self):
        req = Request("T1", "write", "x")
        self.assertEqual(rank([pool(windows=[W(99.9, 72)], overage=True)], req), [])
        self.assertFalse(rank([pool(windows=[W(50, 72)], overage=True)], req)[0].needs_approval)

    def test_needs_shell_skips_agy(self):
        p = pool("google:gemini", [W(10, 72)], cli="agy", models=("gemini-4-pro",))
        req = Request("T1", "write", "x", needs_shell=True)
        self.assertEqual(rank([p], req), [])
        self.assertEqual(rank([p], req, cfg={**CFG, "agy_allow_shell": True})[0].cli, "agy")
        self.assertEqual(len(rank([p], Request("T1", "write", "x"))), 1)

    def test_quota_unknown_ranks_after_known_headroom(self):
        unk = pool("anthropic", [], cli="claude", models=("sonnet",), status="quota_unknown")
        known = pool("chatgpt", [W(50, 72)])
        self.assertEqual([c.pool for c in rank([unk, known])], ["chatgpt", "anthropic"])
        self.assertEqual(rank([unk])[0].urgency, 0)

    def test_measured_cost_overrides_default(self):
        row = {"pool": "chatgpt", "tier": "T0", "kind": "read", "delta": {"weekly": 10}}
        self.assertEqual(pick.estimate_cost("chatgpt", "T0", "read", "weekly", [row] * 3), 10)
        self.assertEqual(pick.estimate_cost("chatgpt", "T0", "read", "weekly", [row] * 2), 0.5)
        got = rank([pool(windows=[W(50, 72)])], ledger=[row] * 3)
        self.assertEqual(got[0].est_cost, {"weekly": 10})

    def test_estimate_cost_ignores_garbage_deltas(self):
        """M1"""
        row = lambda d: {"pool": "chatgpt", "tier": "T0", "kind": "read", "delta": {"weekly": d}}
        bad = [row(None), row("x"), row(-3), row(True), row([1])]
        good = [row(10)] * 3
        self.assertEqual(pick.estimate_cost("chatgpt", "T0", "read", "weekly", bad + good), 10)
        self.assertEqual(pick.estimate_cost("chatgpt", "T0", "read", "weekly", bad + good[:2]), 0.5)

    def test_expired_window_is_stale_not_zero_percent_used(self):
        """I6: a cached window whose reset already passed says nothing about the new window."""
        stale = pool("chatgpt", [W(90, -1)])
        (c,) = rank([stale])
        self.assertIn("stale", c.reason)
        self.assertEqual((c.urgency, c.est_cost, c.fits), (0.0, {}, True))  # quota-unknown, not 100% headroom
        known = pool("anthropic", [W(50, 72)], cli="claude", models=("sonnet",))
        self.assertEqual([x.pool for x in rank([stale, known])], ["anthropic", "chatgpt"])
        # only the live window decides fit; the stale one does not count as headroom either way
        mixed = pool("chatgpt", [W(99.9, 1, 300, "5h"), W(5, -2)])
        self.assertEqual(rank([mixed]), [])  # live 5h has 0.1% left < est 3%
        ok = pool("chatgpt", [W(10, 1, 300, "5h"), W(99, -2)])
        (c,) = rank([ok])
        self.assertEqual(set(c.est_cost), {"5h"})
        self.assertIn("stale", c.reason)

    def test_size_class_and_unknown_window_default(self):
        self.assertEqual([pick.size_class(*a) for a in
                          [("T0", "write"), ("T0", "review"), ("T1", "review"), ("T1", "read"),
                           ("T2", "read"), ("T2", "review"), ("T1", "write")]],
                         ["S", "S", "S", "M", "M", "M", "L"])
        self.assertEqual(pick.estimate_cost("p", "T1", "write", "300m", []), 4)

    def test_agy_slug_carries_the_effort(self):
        """Real `agy models` lists one slug per effort (gemini-4-neon-low/medium/high); the tier picks the slug."""
        p = pool("google:gemini", [W(10, 72)], cli="agy",
                 models=("gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low"))
        for tier, eff in (("T0", "low"), ("T1", "medium")):
            c = rank([p], Request(tier, "read", "x"))[0]
            self.assertEqual((c.model, c.effort), (f"gemini-4-neon-{eff}", eff))

    def test_model_suffix_effort_and_candidate_dict(self):
        p = pool("cursor", [W(10, 72)], cli="cursor", models=("composer-2.5", "composer-2.5-medium"))
        c = rank([p], Request("T1", "read", "x"))[0]
        self.assertEqual((c.model, c.effort), ("composer-2.5-medium", "medium"))
        json.dumps(c.to_dict())

    def test_model_scoped_window_only_gates_that_model(self):
        p = pool("anthropic", [W(10, 72), W(100, 72, name="weekly:fable")], cli="claude", models=("sonnet",))
        self.assertEqual(len(rank([p])), 1)

    def test_rank_uses_sonnet_when_only_fable_window_is_full(self):
        # end to end: real discover() output (stub claude, weekly:fable at 100%) -> rank
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        env = {**_platform.home_env(d), "LANES_CACHE": d + "/cache", "LANES_CONFIG": d + "/config.json",
               "STUB_MODE": "fable_full", "STUB_PI_READY": "", "STUB_OC": "deepseek:key",
               "PATH": f"{_platform.stubs_dir()}{os.pathsep}{os.environ['PATH']}"}
        with mock.patch.dict(os.environ, env):
            for k in ADAPTERS["claude"]["env_strip"]:
                os.environ.pop(k, None)
            now = datetime(2026, 11, 26, 14, 0, tzinfo=zone("Europe/Istanbul")).timestamp()
            inv = discover.discover(ADAPTERS, CFG, False, False, now)
        pools = {k: Pool.from_dict(v) for k, v in inv["pools"].items()}
        caps = json.loads((ROOT / "capabilities.json").read_text())
        got = pick.rank(pools, caps, ADAPTERS, CFG, Request("T1", "read", "x"), [], now)
        self.assertIn("sonnet", [c.model for c in got if c.pool == "anthropic"])

    def test_n_limits_results(self):
        ps = [pool("chatgpt", [W(10, 72)]), pool("anthropic", [W(10, 72)], cli="claude", models=("sonnet",))]
        self.assertEqual(len(rank(ps, Request("T0", "read", "x", n=1))), 1)



FAMILY = {"models": [
    {"pattern": "gpt-*-luna*", "pool": "chatgpt", "cli": "codex", "tiers": ["T0"], "strengths": []},
    {"pattern": "gpt-*-sol*", "pool": "chatgpt", "tiers": ["T1", "T2"], "strengths": []},
    {"pattern": "gpt-5.5*", "pool": "chatgpt", "tiers": [], "strengths": []},
    {"pattern": "gemini-*-flash*", "pool": "google:gemini", "tiers": ["T0"], "strengths": []},
    {"pattern": "gemini-*", "pool": "google:gemini", "tiers": ["T1", "T2"], "strengths": []},
]}


def frank(pools, req):
    return pick.rank({p.id: p for p in pools}, FAMILY, ADAPTERS, CFG, req, [], NOW)


class FamilyRules(unittest.TestCase):
    def test_version_key_orders_generations(self):
        order = ["gpt-5.6-sol", "gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-sol", "gpt-10-sol"]
        self.assertEqual(sorted(reversed(order), key=pick.version_key), order)
        self.assertGreater(pick.version_key("claude-sonnet-5-5"), pick.version_key("claude-sonnet-5"))
        self.assertGreater(pick.version_key("gemini-4-neon"), pick.version_key("gemini-4-neon-preview"))
        self.assertEqual(pick.version_key("gemini-4-neon-high"), pick.version_key("gemini-4-neon"))
        self.assertEqual(max(["gemini-4-flash-preview-09-2026", "gemini-4-flash"], key=pick.version_key), "gemini-4-flash")
        self.assertEqual(max(["claude-opus-4-5-20251101", "claude-opus-5-5"], key=pick.version_key), "claude-opus-5-5")
        self.assertGreater(pick.version_key("gemini-4.2-flash-preview"), pick.version_key("gemini-4-flash"))
        self.assertEqual(max(["gpt-6-sol-2026-03-01", "gpt-6.2-sol"], key=pick.version_key), "gpt-6.2-sol")
        self.assertEqual(max(["gpt-5-2025-08-07", "gpt-5.2"], key=pick.version_key), "gpt-5.2")

    def test_effort_slug_beats_a_newer_model_at_another_effort(self):
        p = pool("google:gemini", [W(10, 72)], cli="agy", models=("gemini-4.2-flash-high", "gemini-4-flash-low"))
        self.assertEqual(frank([p], Request("T0", "read", "x"))[0].model, "gemini-4-flash-low")
        plain = pool("cursor", [W(10, 72)], cli="cursor", models=("claude-sonnet-6", "claude-sonnet-5-5-high"))
        caps = {"models": [{"pattern": "claude-sonnet-*", "pool": "cursor", "cli": "cursor", "tiers": ["T2"], "strengths": []}]}
        got = pick.rank({"cursor": plain}, caps, ADAPTERS, CFG, Request("T2", "review", "x"), [], NOW)
        self.assertEqual(got[0].model, "claude-sonnet-6")  # a newer plain slug is not passed over

    def test_newest_model_of_the_family_wins(self):
        p = pool(windows=[W(10, 72)], models=("gpt-5.6-sol", "gpt-6.2-sol", "gpt-6-sol", "gpt-6-luna"))
        self.assertEqual(frank([p], Request("T2", "review", "x"))[0].model, "gpt-6.2-sol")
        self.assertEqual(frank([p], Request("T0", "read", "x"))[0].model, "gpt-6-luna")

    def test_a_model_belongs_to_its_first_rule_only(self):
        """A T1 job must not land on a flash model through the broad gemini-* rule."""
        p = pool("google:gemini", [W(10, 72)], cli="agy",
                 models=("gemini-4.2-flash-medium", "gemini-4.2-flash-low", "gemini-4-neon-medium", "gemini-4-neon-low"))
        self.assertEqual(frank([p], Request("T1", "read", "x"))[0].model, "gemini-4-neon-medium")
        self.assertEqual(frank([p], Request("T0", "read", "x"))[0].model, "gemini-4.2-flash-low")
        only_flash = pool("google:gemini", [W(10, 72)], cli="agy", models=("gemini-4.2-flash-medium",))
        self.assertEqual(frank([only_flash], Request("T1", "read", "x")), [])

    def test_rule_without_tiers_is_never_routed(self):
        p = pool(windows=[W(10, 72)], models=("gpt-5.5",))
        self.assertEqual(frank([p], Request("T1", "read", "x")), [])

    def test_unmapped_lists_only_live_pools_with_rules_and_folds_effort(self):
        ps = {"chatgpt": pool(models=("gpt-6-luna", "gpt-5.5", "gpt-7-nova")),
              "google:gemini": pool("google:gemini", cli="agy", models=("gemini-4-neon-low",)),
              "api:deepseek": pool("api:deepseek", cli="opencode", models=("deepseek-v4",), billing="api"),
              "kimi": pool("kimi", cli="kimi", models=("kimi-x",), status="not_logged_in")}
        agy_pool = pool("google:claude-gpt", cli="agy", models=("claude-haiku-5-5-low", "claude-haiku-5-5-high"))
        ps[agy_pool.id] = agy_pool
        caps = {"models": FAMILY["models"] + [{"pattern": "kimi-*", "pool": "kimi", "cli": "kimi", "tiers": ["T1"], "strengths": []},
                                              {"pattern": "claude-opus-*", "pool": "google:claude-gpt", "cli": "agy", "tiers": ["T2"],
                                               "strengths": []}]}
        got = pick.unmapped(ps, caps)
        self.assertEqual([(u["pool"], u["model"]) for u in got],
                         [("chatgpt", "gpt-7-nova"), ("google:claude-gpt", "claude-haiku-5-5")])

    def test_unmapped_ignores_router_catalogs(self):
        caps = FAMILY
        p = Pool("chatgpt", "codex", "usable", "subscription", False, [], ["gpt-6-luna"], "", NOW,
                 [{"cli": "codex", "provider": None, "models": ["gpt-6-luna"]},
                  {"cli": "opencode", "provider": "openai", "models": ["gpt-6-luna", "o9-mini"]}])
        self.assertEqual(pick.unmapped({"chatgpt": p}, caps), [])
        # codex missing: the opencode route is the pool's only way in, and its catalog still is not reported
        only = Pool("chatgpt", "opencode", "usable", "subscription", False, [], ["o9-mini"], "", NOW,
                    [{"cli": "opencode", "provider": "openai", "models": ["gpt-6-luna", "o9-mini", "gpt-4o"]}])
        self.assertEqual(pick.unmapped({"chatgpt": only}, caps), [])

    def test_issue_url_carries_names_only(self):
        from urllib.parse import parse_qs, urlparse
        url = pick.issue_url([{"pool": "chatgpt", "cli": "codex", "provider": None, "model": "gpt-7-nova"},
                              {"pool": "xai", "cli": "pi", "provider": "xai", "model": "grok-5"}], "2.3.0")
        u = urlparse(url)
        self.assertEqual((u.netloc, u.path), ("github.com", "/CosmosExmo/lanes/issues/new"))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.assertEqual(q["template"], "unmapped-model.yml")
        self.assertEqual(q["title"], "Unmapped model: gpt-7-nova, grok-5")
        self.assertEqual(q["models"], "gpt-7-nova (pool chatgpt, via codex)\ngrok-5 (pool xai, via pi/xai)")
        self.assertEqual(q["version"], "2.3.0")


if __name__ == "__main__":
    unittest.main()
