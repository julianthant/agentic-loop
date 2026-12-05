import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fleet.accounts.pick import pick_from_stores, pick_seat
from fleet.config.machine import DEFAULT_TIERS
from fleet.store.accounts import AccountKey, AccountsStore, AccountUsage, UsageReading, UsageWindow
from fleet.store.leases import Lease, LeaseSession, open_project

NOW = 1_000


def account(number, agent, *, host="host", used=25, available=True, reason=None, reset=None):
    return AccountUsage(
        AccountKey(host, agent, str(number)), available, reason,
        (UsageWindow("session", used, reset),), NOW, NOW, False, None,
    )


SOL, SONNET, NEON = DEFAULT_TIERS["normal"]


def lease(issue, seat, *, age=0, role="coder"):
    session = LeaseSession("dispatch", "terminal", seat.account.host, seat.account.account,
                           seat.route, "normal")
    return Lease(issue, role, "owner/repo", "coding", None, session, 0, NOW - age,
                 NOW - age, None, age)


class PickSeatTests(unittest.TestCase):
    def test_tier_role_and_kind_choose_the_configured_route(self):
        accounts = [account(1, "codex"), account(2, "claude"), account(3, "antigravity")]
        for tier, routes in DEFAULT_TIERS.items():
            claude = next(route for route in routes if route.startswith("claude/"))
            cases = (
                ("coder", "backend", None, routes[0]),
                ("reviewer", "backend", routes[0], routes[1]),
                ("coder", "UI", None, claude),
                ("reviewer", "UI", claude, None),
            )
            for role, kind, coder_route, expected in cases:
                with self.subTest(tier=tier, role=role, kind=kind):
                    result = pick_seat(
                        tier, kind, role, DEFAULT_TIERS, accounts, (), now=NOW,
                        coder_route=coder_route,
                    )
                    self.assertEqual(result.route, expected)
                    self.assertEqual(result.account.agent if result.account else None,
                                     expected.split("/")[0] if expected else None)
                    self.assertEqual(result.wait_reasons, ())

    def test_reviewer_skips_the_same_model_at_another_effort(self):
        route = "codex/example/medium"
        other_effort = "codex/example/high"
        alternative = "claude/alternative/medium"
        result = pick_seat(
            "custom", "backend", "reviewer", {"custom": [route, other_effort, alternative]},
            [account(1, "codex"), account(2, "claude")], (), now=NOW, coder_route=route,
        )
        self.assertEqual(result.route, alternative)

    def test_skips_out_accounts_and_wait_reports_one_reason_per_route(self):
        accounts = [
            account(1, "codex", available=False, reason="quota hold"),
            account(2, "claude", available=False, reason="quota exhausted"),
            account(3, "antigravity", available=False, reason="usage source unavailable"),
        ]
        result = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, (), now=NOW)
        self.assertIsNone(result.account)
        self.assertEqual(result.wait_reasons, (
            f"{SOL}: quota hold",
            f"{SONNET}: quota exhausted",
            f"{NEON}: usage source unavailable",
        ))
        accounts.append(account(4, "claude"))
        result = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, (), now=NOW)
        self.assertEqual((result.route, result.account), (SONNET, accounts[3].key))

    def test_explicit_route_overrides_tier_and_does_not_fall_back(self):
        outside_tier = "grok/example/high"
        accounts = [account(1, "codex"), account(2, "grok")]
        for candidates, expected in ((accounts, outside_tier), (accounts[:1], None)):
            with self.subTest(expected=expected):
                result = pick_seat(
                    "normal", "backend", "coder", DEFAULT_TIERS, candidates, (), now=NOW,
                    override=outside_tier,
                )
                self.assertEqual(result.route, expected)
                self.assertEqual(result.wait_reasons,
                                 () if expected else (f"{outside_tier}: no configured account",))

    def test_unavailable_claude_seat_makes_ui_coder_wait(self):
        result = pick_seat(
            "normal", "UI", "coder", DEFAULT_TIERS, [account(1, "codex")], (), now=NOW,
        )
        self.assertEqual(result.wait_reasons, (f"{SONNET}: no configured account",))

    def test_ui_override_still_requires_claude(self):
        result = pick_seat(
            "normal", "UI", "coder", DEFAULT_TIERS, [account(1, "codex")], (), now=NOW,
            override=SOL,
        )
        self.assertEqual(result.wait_reasons, (f"{SOL}: UI requires a Claude route",))

    def test_only_live_leases_count_against_capacity(self):
        accounts = [account(1, "codex"), account(2, "claude")]
        limits = {"1": {"sessions": 1}}

        def choose(leases):
            return pick_seat(
                "normal", "backend", "coder", DEFAULT_TIERS, accounts, leases, now=NOW,
                limits=limits,
            )

        first = choose(())
        self.assertEqual(first.route, SOL)
        self.assertEqual(choose([lease(1, first, age=899, role="reviewer")]).route, SONNET)
        self.assertEqual(choose([lease(1, first, age=900)]).route, SOL)

    def test_opus_override_and_zero_limit_apply_to_each_account(self):
        opus = "claude/claude-opus-example/medium"
        replacement = "claude/claude-fable-example/high"
        seats = [account(1, "claude", used=0), account(2, "claude", used=25), account(3, "claude", used=50)]
        limits = {"1": {"sessions": 0}, "2": {"sessions": 1, "opus_as": "claude-fable-example/high"}}

        def choose(routes, role="coder", coder_route=None, leases=()):
            return pick_seat("hard", "backend", role, {"hard": routes}, seats, leases, now=NOW,
                             limits=limits, coder_route=coder_route)

        first = choose([opus])
        self.assertEqual((first.account, first.route), (seats[1].key, replacement))
        for second in (choose([opus], leases=[lease(7, first)]), choose([opus], "reviewer", replacement)):
            self.assertEqual((second.account, second.route), (seats[2].key, opus))
        sonnet = "claude/claude-sonnet-example/medium"
        self.assertEqual(choose([sonnet]).route, sonnet)

    def test_spreads_two_tickets_then_prefers_most_usage_left(self):
        accounts = [account(1, "codex"), account(2, "codex")]

        def choose(leases):
            return pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, leases, now=NOW)

        first = choose(())
        second = choose([lease(1, first)])
        self.assertEqual(first.account, accounts[0].key)
        self.assertEqual(second.account, accounts[1].key)
        accounts[0] = account(1, "codex", used=60)
        third = choose([lease(1, first), lease(2, second)])
        self.assertEqual(third.account, second.account)

    def test_equal_lease_counts_use_the_most_constrained_active_window(self):
        windows = (
            UsageWindow("session", 80, NOW),
            UsageWindow("weekly", 65, None),
        )
        third = AccountUsage(AccountKey("host", "codex", "3"), True, None,
                             windows, NOW, NOW, False, None)
        accounts = [account(1, "codex", used=75), account(2, "codex", used=70), third]
        result = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, (), now=NOW)
        self.assertEqual(result.account, third.key)

    def test_host_restriction_waits_when_only_another_host_has_an_account(self):
        accounts = [account(1, "codex", host="elsewhere")]
        result = pick_seat(
            "normal", "backend", "coder", DEFAULT_TIERS, accounts, (), now=NOW,
            host="target", override=SOL,
        )
        self.assertEqual(result.wait_reasons, (f"{SOL}: no configured account",))


class ReaderTests(unittest.TestCase):
    def test_reads_account_holds_and_leases_from_all_projects(self):
        machine = {
            "tiers": {"normal": [SOL, SONNET]},
            "limits": {"1": {"sessions": 1}},
        }
        main = AccountKey("target", "codex", "1")
        alternative = AccountKey("target", "claude", "2")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            accounts = AccountsStore(root / "accounts.db")
            reading = UsageReading(NOW, (UsageWindow("session", 50, None),))
            accounts.record_pass({main: reading, alternative: reading}, now=NOW)
            with (
                open_project(root / "first.db", clock=lambda: NOW) as first,
                open_project(root / "second.db", clock=lambda: NOW) as second,
            ):
                def choose():
                    return pick_from_stores(
                        "normal", "backend", "coder", machine, accounts, (first, second),
                        now=NOW, host="target",
                    )

                self.assertEqual(choose().account, main)
                second.open_lease(
                    1, "coder", repository="owner/repo", stage="coding",
                    session=LeaseSession("dispatch", "terminal", "other", main.account, SOL, "normal"),
                )
                self.assertEqual(choose().account, alternative)
                accounts.record_quota_hold(alternative, resets_at=NOW + 100)
                self.assertEqual(choose().wait_reasons,
                                 (f"{SOL}: no free sessions", f"{SONNET}: quota hold"))
