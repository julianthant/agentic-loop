import unittest
from collections import Counter

from fleet.accounts.pick import pick_seat
from fleet.store import Lease, LeaseSession
from fleet.store.accounts import AccountKey, AccountUsage, UsageWindow

NOW = 1_000
CODEX = "codex/example-sol/high"
CLAUDE = "claude/claude-opus-example/medium"
TIERS = {"hard": [CODEX, CLAUDE]}


def account(name, agent, *, used=0, available=True, reason=None, host="host"):
    return AccountUsage(AccountKey(host, agent, name), available, reason,
                        (UsageWindow("session", used, None),), NOW, NOW, False, None)


def held(issue, pick, role="coder"):
    return live(issue, pick.account.host, pick.account.account, pick.route, role)


def live(issue, host, name, route, role="coder"):
    session = LeaseSession("dispatch", "terminal", host, name, route, "hard")
    return Lease(issue, role, "owner/repo", "Coding", None, session, 0, NOW - 60, NOW - 60, None, 0)


def batch(accounts, count, limits, leases=()):
    leases, picks = list(leases), []
    for issue in range(count):
        pick = pick_seat("hard", "backend", "coder", TIERS, accounts, leases, now=NOW, limits=limits)
        picks.append(pick)
        if pick.account is not None:
            leases.append(held(100 + issue, pick))
    return picks


class BalanceTests(unittest.TestCase):
    def test_equal_free_capacity_alternates_agents(self):
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 4}, "l": {"sessions": 4}}
        picks = batch(accounts, 4, limits)
        self.assertEqual([pick.route.split("/")[0] for pick in picks], ["codex", "claude", "codex", "claude"])

    def test_more_free_capacity_takes_proportionally_more_starts(self):
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 2}, "l": {"sessions": 4}}
        picks = batch(accounts, 6, limits)
        self.assertEqual(Counter(pick.route.split("/")[0] for pick in picks), {"claude": 4, "codex": 2})
        self.assertEqual(Counter(pick.route.split("/")[0] for pick in picks[:3]), {"claude": 2, "codex": 1})

    def test_an_ineligible_route_is_never_chosen_to_balance(self):
        limits = {"c": {"sessions": 4}, "l": {"sessions": 4}}
        cases = {
            "quota hold": [account("c", "codex"), account("l", "claude", available=False, reason="quota hold")],
            "stop threshold": [account("c", "codex"), account("l", "claude", used=95)],
        }
        stopped = {**limits, "l": {"sessions": 4, "stop": {"session": 90}}}
        for name, accounts in cases.items():
            with self.subTest(name):
                picks = batch(accounts, 3, stopped if name == "stop threshold" else limits)
                self.assertEqual({pick.route for pick in picks}, {CODEX})

    def test_a_full_agent_is_never_chosen_to_balance(self):
        accounts = [account("c", "codex"), account("l", "claude")]
        picks = batch(accounts, 5, {"c": {"sessions": 4}, "l": {"sessions": 1}})
        self.assertEqual(Counter(pick.route.split("/")[0] for pick in picks), {"codex": 4, "claude": 1})

    def test_live_coder_load_steers_the_next_start(self):
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 4}, "l": {"sessions": 4}}
        first = pick_seat("hard", "backend", "coder", TIERS, accounts, [], now=NOW, limits=limits)
        self.assertEqual(first.route, CODEX)
        nxt = pick_seat("hard", "backend", "coder", TIERS, accounts, [held(1, first)], now=NOW, limits=limits)
        self.assertEqual(nxt.route, CLAUDE)
        self.assertEqual(nxt.split, (("codex", 1), ("claude", 0)))

    def test_reviewers_and_ui_keep_their_rules(self):
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 4}, "l": {"sessions": 4}}
        coder = pick_seat("hard", "backend", "coder", TIERS, accounts, [], now=NOW, limits=limits)
        loaded = [held(1, coder), held(2, coder)]
        reviewer = pick_seat("hard", "backend", "reviewer", TIERS, accounts, loaded, now=NOW, limits=limits,
                             coder_route=CLAUDE)
        self.assertEqual(reviewer.route, CODEX)
        ui = pick_seat("hard", "UI", "coder", TIERS, accounts, [], now=NOW, limits=limits)
        self.assertEqual(ui.route, CLAUDE)

    def test_independent_pools_behind_an_agents_routes_add_up(self):
        gpt, spark = "codex/gpt-example/high", "codex/spark-example/high"
        tiers = {"hard": [CLAUDE, gpt, spark]}
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": {"gpt": 3, "spark": 2}}, "l": {"sessions": 4}}
        leases = [live(1, "host", "c", gpt), live(2, "host", "l", CLAUDE)]
        pick = pick_seat("hard", "backend", "coder", tiers, accounts, leases, now=NOW, limits=limits)
        self.assertEqual(pick.route, gpt)

    def test_an_account_shared_across_hosts_counts_its_free_seats_once(self):
        tiers = {"hard": [CLAUDE, CODEX]}
        accounts = [account("c", "codex", host="one"), account("c", "codex", host="two"), account("l", "claude")]
        limits = {"c": {"sessions": 3}, "l": {"sessions": 4}}
        leases = [live(1, "one", "c", CODEX), live(2, "host", "l", CLAUDE)]
        pick = pick_seat("hard", "backend", "coder", tiers, accounts, leases, now=NOW, limits=limits)
        self.assertEqual(pick.route, CLAUDE)

    def test_weighted_family_offers_count_only_the_seats_that_fit(self):
        gpt, spark = "codex/gpt-example/high", "codex/spark-example/high"
        tiers = {"hard": [gpt, spark, CLAUDE]}
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": {"gpt": 2, "spark": 4}, "capacity": 5,
                        "weights": {"gpt-example/high": 1, "spark-example/high": 3}},
                  "l": {"sessions": 4}}
        leases = [live(1, "host", "c", gpt), live(2, "host", "l", CLAUDE)]
        pick = pick_seat("hard", "backend", "coder", tiers, accounts, leases, now=NOW, limits=limits)
        self.assertEqual(pick.route, CLAUDE)

    def test_idle_families_under_one_session_each_add_a_seat_within_a_shared_cap(self):
        gpt, spark = "codex/gpt-example/high", "codex/spark-example/high"
        tiers = {"hard": [gpt, spark, CLAUDE]}
        accounts = [account("c", "codex", used=60), account("l", "claude")]
        limits = {"c": {"sessions": 3, "one_session": {"session": 50}}, "l": {"sessions": 3}}
        leases = [live(1, "host", "c", "codex/o4-example/high"), live(2, "host", "l", CLAUDE)]
        pick = pick_seat("hard", "backend", "coder", tiers, accounts, leases, now=NOW, limits=limits)
        self.assertEqual(pick.route, gpt)

    def test_each_host_offer_keeps_its_own_slots_and_weight(self):
        accounts = [reading("one", 60, 0), reading("two", 0, 95), account("l", "claude")]
        pick = pick_seat("hard", "backend", "coder", {"hard": [LIGHT, HEAVY, CLAUDE]}, accounts, OFFER_LEASES,
                         now=NOW, limits=offer_limits({"gpt": 5, "o4": 1}, 5, True, (1, 3), 4))
        self.assertEqual(pick.route, CLAUDE)

    def test_tripped_offers_of_one_family_share_one_seat(self):
        accounts = [reading("one", 60, 0), account("l", "claude")]
        pick = pick_seat("hard", "backend", "coder", {"hard": [CLAUDE, LIGHT, HEAVY]}, accounts, OFFER_LEASES,
                         now=NOW, limits=offer_limits({"gpt": 5, "o4": 1}, 5, True, (1, 3), 3))
        self.assertEqual(pick.route, CLAUDE)

    def test_free_seats_stop_at_eight_grants(self):
        tiers = {"hard": [CLAUDE, CODEX]}
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 10}, "l": {"sessions": 9}}
        leases = [live(1, "host", "c", CODEX), live(2, "host", "l", CLAUDE)]
        pick = pick_seat("hard", "backend", "coder", tiers, accounts, leases, now=NOW, limits=limits)
        self.assertEqual(pick.route, CLAUDE)

    def test_free_seats_follow_the_admission_order_of_the_tier_routes(self):
        heavy, light = "codex/sol-heavy/high", "codex/sol-light/high"
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 10, "capacity": 5,
                        "weights": {"sol-heavy/high": 3, "sol-light/high": 1, "example-sol/high": 1}},
                  "l": {"sessions": 4}}
        leases = [live(1, "host", "c", CODEX), live(2, "host", "l", CLAUDE)]
        for routes, expected in (([heavy, light, CLAUDE], CLAUDE), ([light, heavy, CLAUDE], light)):
            with self.subTest(routes=routes):
                pick = pick_seat("hard", "backend", "coder", {"hard": routes}, accounts, leases, now=NOW, limits=limits)
                self.assertEqual(pick.route, expected)

    def test_free_seats_stop_at_the_first_refused_admission(self):
        tiers = {"hard": [CLAUDE, CODEX]}
        accounts = [account("c", "codex"), account("l", "claude")]
        limits = {"c": {"sessions": 8, "capacity": 4, "weights": {"example-sol/high": 2}}, "l": {"sessions": 4}}
        leases = [live(1, "host", "c", CODEX), live(2, "host", "l", CLAUDE)]
        pick = pick_seat("hard", "backend", "coder", tiers, accounts, leases, now=NOW, limits=limits)
        self.assertEqual(pick.route, CLAUDE)


LIGHT, HEAVY, OTHER = "codex/gpt-light/high", "codex/gpt-heavy/high", "codex/o4-example/high"
OFFER_LEASES = [live(1, "one", "c", OTHER), live(2, "host", "l", CLAUDE)]


def reading(host, session, weekly):
    return AccountUsage(AccountKey(host, "codex", "c"), True, None,
                        (UsageWindow("session", session, None), UsageWindow("weekly", weekly, None)),
                        NOW, NOW, False, None)


def offer_limits(caps, capacity, stop, weights, claude_sessions):
    rule = {"sessions": caps, "one_session": {"session": 50}}
    if capacity is not None:
        rule |= {"capacity": capacity, "weights": {"gpt-light/high": weights[0], "gpt-heavy/high": weights[1],
                                                   "o4-example/high": 1}}
    if stop:
        rule["model_stop"] = {"gpt-light": {"weekly": 90}}
    return {"c": rule, "l": {"sessions": claude_sessions}}
