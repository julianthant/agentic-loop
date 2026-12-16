import unittest
from datetime import UTC, datetime

from fleet.accounts.pick import pick_seat
from fleet.store import Lease, LeaseSession
from fleet.store.accounts import AccountKey, AccountUsage, UsageWindow

NOW = datetime(2026, 12, 8, 12, tzinfo=UTC).timestamp()
RESET = datetime(2026, 12, 12, tzinfo=UTC).timestamp()
CODEX = "codex/example-sol/high"
CLAUDE = "claude/claude-opus-example/medium"
TIERS = {"normal": [CODEX, CLAUDE], "hard": [CODEX, CLAUDE]}
ORCHESTRATOR = {"base": {"claude": 2}}
FILL = {"sessions": 4, "fill_weekly_by": "2026-12-10", "one_session": {"session": 90}}


def account(name, agent, *, session=0, weekly=0):
    windows = (UsageWindow("session", session, None), UsageWindow("weekly", weekly, RESET))
    return AccountUsage(AccountKey("host", agent, name), True, None, windows, NOW, NOW, False, None)


def live(issue, name, route, tier="normal", role="coder"):
    session = LeaseSession("dispatch", "terminal", "host", name, route, tier)
    return Lease(issue, role, "owner/repo", "Coding", None, session, 0, NOW - 60, NOW - 60, None, 0)


ACCOUNTS = [account("c", "codex"), account("l", "claude")]
LIMITS = {"c": {"sessions": 16}, "l": {"sessions": 4}}


def choose(leases=(), tier="normal", tiers=TIERS, accounts=ACCOUNTS, limits=LIMITS, split=None, role="coder"):
    return pick_seat(tier, "backend", role, tiers, accounts, leases, now=NOW, limits=limits, split=split,
                     coder_route=None if role == "coder" else "grok/other/high")


class WeightedSplitTests(unittest.TestCase):
    def test_one_hard_coder_weighs_two_normal_ones_and_route_order_breaks_the_tie(self):
        leases = [live(1, "l", CLAUDE, "hard"), live(2, "c", CODEX), live(3, "c", CODEX)]
        for tier in ("normal", "hard"):
            for routes in ([CODEX, CLAUDE], [CLAUDE, CODEX]):
                with self.subTest(tier=tier, routes=routes):
                    pick = choose(leases, tier, tiers={tier: routes})
                    self.assertEqual(pick.route, routes[0])
                    self.assertEqual(dict(pick.split), {"codex": 2, "claude": 2})

    def test_the_orchestrator_counts_against_claude_until_codex_reaches_four(self):
        leases = [live(1, "l", CLAUDE, "hard")]
        for issue in range(2, 6):
            pick = choose(leases, tiers={"normal": [CLAUDE, CODEX]}, split=ORCHESTRATOR)
            self.assertEqual(pick.route, CODEX)
            leases.append(live(issue, "c", CODEX))
        self.assertEqual(choose(leases, tiers={"normal": [CLAUDE, CODEX]}, split=ORCHESTRATOR).route, CLAUDE)

    def test_reviewers_and_advisors_count_in_the_load(self):
        for role in ("reviewer", "advisor"):
            with self.subTest(role=role):
                self.assertEqual(choose([live(1, "c", CODEX, role=role)]).route, CLAUDE)

    def test_configured_weights_replace_the_defaults(self):
        leases = [live(1, "l", CLAUDE, "hard"), live(2, "c", CODEX), live(3, "c", CODEX)]
        self.assertEqual(choose(leases, split={"hard": 3}).route, CODEX)
        self.assertEqual(choose(leases, split={"hard": 1}).route, CLAUDE)

    def test_a_hard_ticket_takes_the_agent_with_lower_weighted_load(self):
        leases = [live(1, "l", CLAUDE, "hard"), live(2, "c", CODEX)]
        pick = choose(leases, "hard", tiers={"hard": [CLAUDE, CODEX]})
        self.assertEqual(pick.route, CODEX)
        self.assertEqual(dict(pick.split), {"claude": 2, "codex": 1})

    def test_a_hard_ticket_skips_a_full_claude_account(self):
        limits = {**LIMITS, "l": {"sessions": 1}}
        leases = [live(1, "c", CODEX, "hard")]
        self.assertEqual(choose(leases, "hard", limits=limits).route, CLAUDE)
        self.assertEqual(choose([*leases, live(2, "l", CLAUDE)], "hard", limits=limits).route, CODEX)


class FillTargetTests(unittest.TestCase):
    limits = {"c": {"sessions": 16}, "l": FILL}

    def pick(self, tier="normal", *, session=16, weekly=29, rule=FILL, role="coder"):
        accounts = [account("c", "codex"), account("l", "claude", session=session, weekly=weekly)]
        return choose([live(1, "l", CLAUDE, "hard")], tier, accounts=accounts, limits={**self.limits, "l": rule},
                      split=ORCHESTRATOR, role=role)

    def test_an_account_behind_its_pace_takes_the_coder_in_every_tier(self):
        for tier in ("normal", "hard"):
            with self.subTest(tier=tier):
                pick = self.pick(tier)
                self.assertEqual(pick.route, CLAUDE)
                self.assertEqual(pick.fill, "claude weekly 29% of 58% pace")

    def test_on_pace_at_the_threshold_or_past_the_date_the_even_split_returns(self):
        cases = {"on pace": {"weekly": 59}, "at one_session": {"session": 90},
                 "past the date": {"rule": {**FILL, "fill_weekly_by": "2026-12-07"}}}
        for name, options in cases.items():
            with self.subTest(name):
                pick = self.pick(**options)
                self.assertEqual((pick.route, pick.fill), (CODEX, None))

    def test_the_latest_representable_date_is_a_usable_deadline(self):
        pick = self.pick(rule={**FILL, "fill_weekly_by": "9999-12-31"})
        self.assertEqual(pick.fill, "claude weekly 29% of 50% pace")

    def test_a_filling_account_wins_over_another_account_of_its_agent(self):
        accounts = [account("spare", "claude"), account("l", "claude", weekly=29)]
        pick = choose([live(1, "l", CLAUDE)], accounts=accounts, limits={"spare": {}, "l": FILL})
        self.assertEqual(pick.account.account, "l")

    def test_a_full_filling_account_is_skipped(self):
        self.assertEqual(self.pick(rule={**FILL, "sessions": 1}).route, CODEX)

    def test_the_fill_target_leaves_reviewer_choice_alone(self):
        self.assertEqual(self.pick(role="reviewer").route, CODEX)
