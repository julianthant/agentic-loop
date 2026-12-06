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
                if tier == "top" and role == "coder":
                    continue  # the top tier only advises: test_no_coder_starts_on_the_top_tier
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

    def test_per_model_family_caps_count_and_limit_each_family_separately(self):
        gemini_high = "antigravity/gemini-4-neon-high/-"
        gemini_xhigh = "antigravity/gemini-4-neon-xhigh/-"
        ag_claude = "antigravity/claude-sonnet-5-5/-"
        ag_claude_opus = "antigravity/claude-opus-5-5/-"
        ag_gpt = "antigravity/gpt-oss-120b/-"
        windows = (
            UsageWindow("Gemini Models · Weekly", 10, NOW + 500),
            UsageWindow("Gemini Models · Five Hour", 5, NOW + 100),
            UsageWindow("Claude and GPT models · Weekly", 20, NOW + 500),
            UsageWindow("Claude and GPT models · Five Hour", 0, None),
        )
        seat_account = AccountUsage(
            AccountKey("host", "antigravity", "ag-1"), True, None, windows, NOW, NOW, False, None,
        )
        limits = {"ag-1": {"sessions": {"gemini": 2, "claude": 1}}}

        def choose(route, leases=()):
            return pick_seat(
                "custom", "backend", "coder", {"custom": [route]}, [seat_account], leases,
                now=NOW, limits=limits,
            )

        g1 = choose(gemini_high)
        g2 = choose(gemini_xhigh, leases=[lease(1, g1)])
        self.assertEqual((g1.account, g2.account), (seat_account.key, seat_account.key))
        g3 = choose(gemini_high, leases=[lease(1, g1), lease(2, g2)])
        self.assertIsNone(g3.account)
        self.assertEqual(g3.wait_reasons, (f"{gemini_high}: no free sessions",))

        c1 = choose(ag_claude, leases=[lease(1, g1), lease(2, g2)])
        self.assertEqual((c1.account, c1.route), (seat_account.key, ag_claude))
        c2 = choose(ag_claude_opus, leases=[lease(1, g1), lease(2, g2), lease(3, c1)])
        self.assertIsNone(c2.account)
        self.assertEqual(c2.wait_reasons, (f"{ag_claude_opus}: no free sessions",))

        # Gemini still has room when only Claude is at its cap; an unlisted family defaults to 0 sessions.
        self.assertEqual(choose(gemini_high, leases=[lease(3, c1)]).account, seat_account.key)
        unlisted = choose(ag_gpt, leases=())
        self.assertIsNone(unlisted.account)
        self.assertEqual(unlisted.wait_reasons, (f"{ag_gpt}: no free sessions",))

        zero_claude = {"ag-1": {"sessions": {"Gemini": 2, "Claude": 0}}}
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_claude]}, [seat_account], (),
                      now=NOW, limits=zero_claude).wait_reasons,
            (f"{ag_claude}: no free sessions",),
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini_high]}, [seat_account], (),
                      now=NOW, limits=zero_claude).account,
            seat_account.key,
        )

    def test_bucket_availability_and_usage_judge_only_the_routes_model_family(self):
        gemini = "antigravity/gemini-4-neon-high/-"
        ag_claude = "antigravity/claude-sonnet-5-5/-"
        ag_gpt = "antigravity/gpt-oss-120b/-"
        claude_exhausted = AccountUsage(
            AccountKey("host", "antigravity", "ag-1"), False, "quota exhausted",
            (
                UsageWindow("Gemini Models · Weekly", 0, NOW + 500),
                UsageWindow("Gemini Models · Five Hour", 5, NOW + 100),
                UsageWindow("Claude and GPT models · Weekly", 100, NOW + 500),
                UsageWindow("Claude and GPT models · Five Hour", 0, None),
            ),
            NOW, NOW, False, None,
        )
        gemini_exhausted = AccountUsage(
            AccountKey("host", "antigravity", "ag-2"), False, "quota exhausted",
            (
                UsageWindow("Gemini Models · Weekly", 100, NOW + 500),
                UsageWindow("Claude and GPT models · Weekly", 30, NOW + 500),
            ),
            NOW, NOW, False, None,
        )

        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini]}, [claude_exhausted], (), now=NOW).account,
            claude_exhausted.key,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_claude]}, [claude_exhausted], (),
                      now=NOW).wait_reasons,
            (f"{ag_claude}: quota exhausted",),
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_gpt]}, [claude_exhausted], (),
                      now=NOW).wait_reasons,
            (f"{ag_gpt}: quota exhausted",),
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_claude]}, [gemini_exhausted], (), now=NOW).account,
            gemini_exhausted.key,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini]}, [gemini_exhausted], (),
                      now=NOW).wait_reasons,
            (f"{gemini}: quota exhausted",),
        )

        # Tie-breaking compares only the active windows of the route's model family.
        low_gemini_high_claude = AccountUsage(
            AccountKey("host", "antigravity", "ag-a"), True, None,
            (
                UsageWindow("Gemini Models · Weekly", 10, NOW + 500),
                UsageWindow("Claude and GPT models · Weekly", 93, NOW + 500),
            ),
            NOW, NOW, False, None,
        )
        high_gemini_low_claude = AccountUsage(
            AccountKey("host", "antigravity", "ag-b"), True, None,
            (
                UsageWindow("Gemini Models · Weekly", 40, NOW + 500),
                UsageWindow("Claude and GPT models · Weekly", 20, NOW + 500),
            ),
            NOW, NOW, False, None,
        )
        pair = [high_gemini_low_claude, low_gemini_high_claude]
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini]}, pair, (), now=NOW).account,
            low_gemini_high_claude.key,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_claude]}, pair, (), now=NOW).account,
            high_gemini_low_claude.key,
        )

    def test_idle_confirmation_stops_counting_once_every_window_has_reset(self):
        route = next(route for route in DEFAULT_TIERS["normal"] if route.startswith("claude/"))
        idle = AccountUsage(
            AccountKey("host", "claude", "idle"), True, None,
            (UsageWindow("session", 0, None), UsageWindow("weekly", 40, NOW + 100)),
            NOW - 3 * 3600, NOW, False, None, NOW,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [route]}, [idle], (), now=NOW).account, idle.key,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [route]}, [idle], (), now=NOW + 100).wait_reasons,
            (f"{route}: usage stale: 3h",),
        )

    def test_missing_family_bucket_stale_reading_and_quota_hold_block_routes(self):
        gemini = "antigravity/gemini-4-neon-high/-"
        ag_claude = "antigravity/claude-sonnet-5-5/-"
        gemini_only = AccountUsage(
            AccountKey("host", "antigravity", "ag-1"), True, None,
            (UsageWindow("Gemini Models · Weekly", 10, NOW + 500),), NOW, NOW, False, None,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini]}, [gemini_only], (), now=NOW).account,
            gemini_only.key,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_claude]}, [gemini_only], (),
                      now=NOW).wait_reasons,
            (f"{ag_claude}: usage source unavailable",),
        )

        stale_and_claude_exhausted = AccountUsage(
            AccountKey("host", "antigravity", "ag-2"), False, "quota exhausted",
            (
                UsageWindow("Gemini Models · Weekly", 0, NOW + 500),
                UsageWindow("Claude and GPT models · Weekly", 100, NOW + 500),
            ),
            NOW, NOW, True, None,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini]}, [stale_and_claude_exhausted], (),
                      now=NOW).wait_reasons,
            (f"{gemini}: usage stale: 0m",),
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [ag_claude]}, [stale_and_claude_exhausted], (),
                      now=NOW).wait_reasons,
            (f"{ag_claude}: quota exhausted",),
        )

        held = AccountUsage(
            AccountKey("host", "antigravity", "ag-3"), False, "quota hold",
            (UsageWindow("Gemini Models · Weekly", 0, NOW + 500),), NOW, NOW, False, NOW + 100,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [gemini]}, [held], (), now=NOW).wait_reasons,
            (f"{gemini}: quota hold",),
        )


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

    def test_reads_bucketed_antigravity_store_rows_per_family(self):
        gemini = "antigravity/gemini-4-neon-high/-"
        ag_claude = "antigravity/claude-sonnet-5-5/-"
        machine = {
            "tiers": {"normal": [ag_claude, gemini]},
            "limits": {"ag-1": {"sessions": {"gemini": 2, "claude": 1}}},
        }
        key = AccountKey("target", "antigravity", "ag-1")
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            accounts = AccountsStore(root / "accounts.db")
            accounts.record_pass({key: UsageReading(NOW, (
                UsageWindow("Gemini Models · Weekly", 0, NOW + 500),
                UsageWindow("Claude and GPT models · Weekly", 100, NOW + 500),
            ))}, now=NOW)
            with open_project(root / "project.db", clock=lambda: NOW) as project:
                picked = pick_from_stores(
                    "normal", "backend", "coder", machine, accounts, (project,), now=NOW, host="target",
                )
                self.assertEqual((picked.route, picked.account), (gemini, key))
