import unittest
from dataclasses import replace

from fleet.accounts.pick import extra_sessions, pick_seat
from fleet.store.accounts import AccountKey, AccountUsage, UsageWindow
from fleet.store.leases import Lease, LeaseSession

NOW = 1_000
SOL = "codex/gpt-6.2-sol/medium"
SOL_HIGH = "codex/gpt-6.2-sol/high"
SONNET = "claude/claude-sonnet-5-5/medium"
TIERS = {"normal": [SOL, SONNET], "high": [SOL_HIGH]}
ONE_SESSION = {"one_session": {"session": 85, "weekly_above": 90}}


def account(name, agent="codex", *, session=10, weekly=10, reset=None):
    windows = (UsageWindow("session", session, reset), UsageWindow("weekly", weekly, None))
    return AccountUsage(AccountKey("host", agent, name), True, None, windows, NOW, NOW, False, None)


def lease(issue, account_name, route=SOL, *, started=0, role="coder", age=0):
    session = LeaseSession(f"ctx_{issue}_{role}", f"term_{issue}_{role}", "host", account_name, route, "normal")
    return Lease(issue, role, "owner/repo", "coding", None, session, 0, started, NOW - age, None, age)


def choose(accounts, leases=(), limits=None, tier="normal"):
    return pick_seat(tier, "backend", "coder", TIERS, accounts, leases, now=NOW, limits=limits)


class OneSessionThresholdTests(unittest.TestCase):
    def test_the_cap_drops_to_one_at_85_percent_five_hour_use(self):
        limits = {"plus": ONE_SESSION}
        held = [lease(1, "plus")]
        below = choose([account("plus", session=84)], held, limits)
        self.assertEqual(below.account, AccountKey("host", "codex", "plus"))
        at = choose([account("plus", session=85)], held, limits)
        self.assertIsNone(at.route)
        self.assertEqual(at.wait_reasons[0], f"{SOL}: plus: one session at 5-hour 85% >= 85%")
        alone = choose([account("plus", session=99)], (), limits)
        self.assertEqual(alone.route, SOL)

    def test_weekly_use_above_90_percent_drops_the_cap_alone_and_90_does_not(self):
        held, limits = [lease(1, "plus")], {"plus": ONE_SESSION}
        self.assertEqual(choose([account("plus", session=5, weekly=90)], held, limits).route, SOL)
        result = choose([account("plus", session=5, weekly=90.5)], held, limits)
        self.assertEqual(result.wait_reasons[0], f"{SOL}: plus: one session at weekly 90.5% > 90%")

    def test_an_account_without_the_key_keeps_its_cap(self):
        result = choose([account("max", session=99, weekly=99)], [lease(1, "max")], {"max": {"sessions": 4}})
        self.assertEqual(result.route, SOL)

    def test_a_reset_window_no_longer_counts(self):
        result = choose([account("plus", session=95, reset=NOW)], [lease(1, "plus")], {"plus": ONE_SESSION})
        self.assertEqual(result.route, SOL)


class StopAndWeightTests(unittest.TestCase):
    def test_a_stop_threshold_refuses_new_starts_and_names_the_account(self):
        limits = {"plus": {"stop": {"session": 95}}}
        result = choose([account("plus", session=96)], (), limits)
        self.assertEqual(result.wait_reasons[0], f"{SOL}: plus: stopped at 5-hour 96% >= 95%")

    def test_a_model_that_drops_to_a_lesser_model_is_unavailable_for_its_routes(self):
        limits = {"plus": {"model_stop": {"gpt-6.2-sol": {"weekly": 90}}}}
        accounts = [account("plus", weekly=91), account("pro", "claude")]
        result = choose(accounts, (), limits)
        self.assertEqual(result.route, SONNET)
        waiting = choose(accounts[:1], (), limits)
        self.assertEqual(waiting.wait_reasons[0], f"{SOL}: plus: gpt-6.2-sol stopped at weekly 91% >= 90%")

    def test_weighted_capacity_counts_each_held_route_by_its_weight(self):
        limits = {"plus": {"capacity": 4, "weights": {"gpt-6.2-sol/high": 2}}}
        accounts = [account("plus")]
        self.assertEqual(choose(accounts, [lease(1, "plus", SOL_HIGH), lease(2, "plus")], limits).route, SOL)
        full = choose(accounts, [lease(1, "plus", SOL_HIGH), lease(2, "plus", SOL_HIGH)], limits, tier="high")
        self.assertEqual(full.wait_reasons, (f"{SOL_HIGH}: plus: capacity 4 used",))
        self.assertEqual(choose(accounts, [lease(1, "plus", SOL_HIGH), lease(2, "plus")], limits, "high").route,
                         None)


    def test_a_reviewer_holds_its_seat_until_its_active_tool_deadline(self):
        accounts = [account("plus"), account("pro", "claude")]
        limits = {"plus": {"sessions": 1}}
        reviewer = lease(1, "plus", age=950, role="reviewer")
        active = replace(reviewer, harness={"turn": {"phase": "generating", "at": 50, "tools": {"tool": NOW + 1}}})
        expired = replace(reviewer, harness={"turn": {"phase": "generating", "at": 50, "tools": {"tool": NOW}}})
        self.assertEqual(choose(accounts, [active], limits).route, SONNET)
        self.assertEqual(choose(accounts, [expired], limits).route, SOL)

    def test_idle_workers_keep_their_seats_until_death_or_legacy_expiry(self):
        accounts = [account("plus"), account("pro", "claude")]
        limits = {"plus": {"sessions": 1}}
        turn = {"phase": "idle", "at": NOW - 5, "tools": {}}
        for role in ("coder", "reviewer", "advisor"):
            with self.subTest(role=role):
                idle = replace(lease(1, "plus", age=5, role=role), harness={"turn": turn})
                dead = replace(idle, harness={**idle.harness, "liveness": "exited", "observed_at": NOW})
                expired = replace(idle, updated_at=NOW - 900)
                self.assertEqual(choose(accounts, [idle], limits).route, SONNET)
                self.assertEqual(choose(accounts, [dead], limits).route, SOL)
                self.assertEqual(choose(accounts, [expired], limits).route, SOL)


class ExtraSessionTests(unittest.TestCase):
    def test_all_but_the_oldest_live_session_move_off_an_account_over_its_threshold(self):
        limits = {"plus": ONE_SESSION, "max": {}}
        accounts = [account("plus", session=87), account("max", "claude", session=99)]
        leases = [
            lease(2, "plus", started=200), lease(1, "plus", started=100), lease(3, "plus", started=300, age=900),
            lease(4, "max", SONNET, started=50), lease(5, "max", SONNET, started=60),
        ]
        over, moves, last = extra_sessions(accounts, leases, limits, NOW)
        self.assertEqual(over, {("codex", "plus"): "5-hour 87% >= 85%"})
        self.assertEqual([(moved.issue, reason) for moved, reason in moves],
                         [(2, "plus: one session at 5-hour 87% >= 85%")])
        self.assertEqual(last, [])
        _, _, last = extra_sessions([account("plus", session=98)], leases, limits, NOW)
        self.assertEqual([(kept.issue, reason) for kept, reason in last], [(1, "plus: 5-hour 98% >= 98%")])

    def test_an_uncapped_account_with_a_weekly_rule_keeps_one_session_and_ignores_five_hour_use(self):
        grok = "grok/grok-4.7/high"
        limits = {"grok": {"one_session": {"weekly_above": 94}}}
        leases = [lease(1, "grok", grok, started=100), lease(2, "grok", grok, started=200),
                  lease(3, "grok", grok, started=300)]
        _, moves, _ = extra_sessions([account("grok", "grok", session=99, weekly=94.5)], leases, limits, NOW)
        self.assertEqual([moved.issue for moved, _ in moves], [2, 3])
        over, moves, _ = extra_sessions([account("grok", "grok", session=99, weekly=94)], leases, limits, NOW)
        self.assertEqual((over, moves), ({}, []))

    def test_a_max_account_drops_from_ten_to_one_at_94_five_hour_or_96_weekly(self):
        opus = "claude/claude-opus-5-5/medium"
        limits = {"max": {"sessions": 10, "one_session": {"session": 94, "weekly": 96}}}
        leases = [lease(issue, "max", opus, started=issue) for issue in (1, 2, 3)]

        def pick(**usage):
            return pick_seat("hard", "backend", "coder", {"hard": [opus]}, [account("max", "claude", **usage)],
                             leases, now=NOW, limits=limits)

        self.assertEqual(pick(session=93.9, weekly=95.9).route, opus)
        self.assertEqual(pick(session=94).wait_reasons, (f"{opus}: max: one session at 5-hour 94% >= 94%",))
        self.assertEqual(pick(weekly=96).wait_reasons, (f"{opus}: max: one session at weekly 96% >= 96%",))
        _, moves, last = extra_sessions([account("max", "claude", session=10, weekly=98)], leases, limits, NOW)
        self.assertEqual(([moved.issue for moved, _ in moves], [kept.issue for kept, _ in last]), ([2, 3], [1]))


GEMINI = "antigravity/gemini-4-neon/xhigh"
AG_SONNET = "antigravity/claude-sonnet-5-5/medium"


def buckets(gemini_hour=10, gemini_week=10, claude_hour=10, claude_week=10):
    windows = (UsageWindow("Gemini Models · Five Hour", gemini_hour, None),
               UsageWindow("Gemini Models · Weekly", gemini_week, None),
               UsageWindow("Claude and GPT models · Five Hour", claude_hour, None),
               UsageWindow("Claude and GPT models · Weekly", claude_week, None))
    return AccountUsage(AccountKey("host", "antigravity", "ag"), True, None, windows, NOW, NOW, False, None)


class BucketThresholdTests(unittest.TestCase):
    SESSIONS = {"sessions": {"gemini": 2, "claude": 1}}

    def pick(self, route, usage, leases=(), **rule):
        return pick_seat("t", "backend", "coder", {"t": [route]}, [usage], leases, now=NOW,
                         limits={"ag": {**self.SESSIONS, **rule}})

    def test_thresholds_read_the_windows_of_the_route_family_beside_per_family_caps(self):
        held = [lease(1, "ag", GEMINI)]
        one = {"one_session": {"session": 85}}
        hot = buckets(gemini_hour=87)
        self.assertEqual(self.pick(GEMINI, hot, held, **one).wait_reasons,
                         (f"{GEMINI}: ag: one session at Gemini Models · Five Hour 87% >= 85%",))
        self.assertEqual(self.pick(AG_SONNET, hot, held, **one).route, AG_SONNET)
        self.assertEqual(self.pick(GEMINI, buckets(claude_hour=87), held, **one).route, GEMINI)
        stop = {"stop": {"weekly": 90}}
        self.assertEqual(self.pick(AG_SONNET, buckets(claude_week=95), **stop).wait_reasons,
                         (f"{AG_SONNET}: ag: stopped at Claude and GPT models · Weekly 95% >= 90%",))
        self.assertEqual(self.pick(GEMINI, buckets(claude_week=95), **stop).route, GEMINI)
        model_stop = {"model_stop": {"gemini-4-neon": {"weekly": 90}}}
        self.assertIsNone(self.pick(GEMINI, buckets(gemini_week=91), **model_stop).route)
        self.assertEqual(self.pick(GEMINI, buckets(claude_week=91), **model_stop).route, GEMINI)

    def test_weighted_capacity_counts_every_family_beside_per_family_caps(self):
        rule = {"capacity": 2, "weights": {"gemini-4-neon/xhigh": 2}}
        self.assertEqual(self.pick(AG_SONNET, buckets(), [lease(1, "ag", GEMINI)], **rule).wait_reasons,
                         (f"{AG_SONNET}: ag: capacity 2 used",))
        self.assertEqual(self.pick(AG_SONNET, buckets(), [], **rule).route, AG_SONNET)

    def test_each_family_over_its_bucket_keeps_its_own_oldest_session(self):
        limits = {"ag": {**self.SESSIONS, "one_session": {"session": 85}}}
        leases = [lease(1, "ag", AG_SONNET, started=100), lease(2, "ag", GEMINI, started=200),
                  lease(3, "ag", GEMINI, started=300), lease(4, "ag", AG_SONNET, started=400)]
        _, moves, _ = extra_sessions([buckets(gemini_hour=90, claude_hour=90)], leases, limits, NOW)
        self.assertEqual(sorted(moved.issue for moved, _ in moves), [3, 4])
        _, moves, _ = extra_sessions([buckets(gemini_hour=90)], leases, limits, NOW)
        self.assertEqual([moved.issue for moved, _ in moves], [3])

    def test_only_sessions_of_the_family_over_its_bucket_move_and_the_oldest_gets_the_last_call(self):
        limits = {"ag": {**self.SESSIONS, "one_session": {"session": 85}}}
        leases = [lease(1, "ag", GEMINI, started=100), lease(2, "ag", GEMINI, started=200),
                  lease(3, "ag", AG_SONNET, started=300)]
        over, moves, last = extra_sessions([buckets(gemini_hour=98)], leases, limits, NOW)
        self.assertEqual(over, {("antigravity", "ag"): "Gemini Models · Five Hour 98% >= 85%"})
        self.assertEqual([(moved.issue, reason) for moved, reason in moves],
                         [(2, "ag: one session at Gemini Models · Five Hour 98% >= 85%")])
        self.assertEqual([(kept.issue, reason) for kept, reason in last],
                         [(1, "ag: Gemini Models · Five Hour 98% >= 98%")])
        _, moves, last = extra_sessions([buckets(claude_hour=90)], leases, limits, NOW)
        self.assertEqual(([moved.issue for moved, _ in moves], last), ([], []))
