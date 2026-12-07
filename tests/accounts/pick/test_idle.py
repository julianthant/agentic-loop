import unittest
from dataclasses import replace

from fleet.accounts.pick import pick_seat
from fleet.config.machine import DEFAULT_TIERS
from fleet.store.accounts import SIGN_IN_REQUIRED, AccountKey, AccountUsage, UsageWindow

NOW = 1_000


class IdleSeatTests(unittest.TestCase):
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

    def test_a_recent_idle_snapshot_goes_stale_at_its_last_reset(self):
        route = next(route for route in DEFAULT_TIERS["normal"] if route.startswith("claude/"))
        idle = AccountUsage(
            AccountKey("host", "claude", "idle"), True, None, (UsageWindow("weekly", 40, NOW + 100),),
            NOW - 120, NOW, False, None, NOW,
        )
        self.assertEqual(
            pick_seat("custom", "backend", "coder", {"custom": [route]}, [idle], (), now=NOW + 100).wait_reasons,
            (f"{route}: usage stale: 3m",),
        )

    def test_an_open_window_of_another_model_family_keeps_no_route_fresh(self):
        gemini, claude = "antigravity/gemini-4-neon-high/-", "antigravity/claude-sonnet-5-5/-"
        idle = AccountUsage(
            AccountKey("host", "antigravity", "ag"), True, None,
            (UsageWindow("Gemini Models · Weekly", 40, NOW + 50),
             UsageWindow("Claude and GPT models · Weekly", 20, NOW + 500)),
            NOW - 3 * 3600, NOW, False, None, NOW,
        )

        def choose(route):
            return pick_seat("custom", "backend", "coder", {"custom": [route]}, [idle], (), now=NOW + 100)

        self.assertEqual(choose(gemini).wait_reasons, (f"{gemini}: usage stale: 3h",))
        self.assertEqual(choose(claude).account, idle.key)

    def test_a_current_failure_is_named_before_retained_exhaustion(self):
        route = next(route for route in DEFAULT_TIERS["normal"] if route.startswith("claude/"))
        failed = AccountUsage(
            AccountKey("host", "claude", "failed"), False, "usage read failed: network",
            (UsageWindow("weekly", 100, NOW + 500),), NOW - 60, NOW, True, None, None, "network",
        )

        def wait(account):
            return pick_seat("custom", "backend", "coder", {"custom": [route]}, [account], (), now=NOW).wait_reasons

        self.assertEqual(wait(failed), (f"{route}: usage read failed: network",))
        self.assertEqual(wait(replace(failed, quota_until=NOW + 100)), (f"{route}: quota hold",))
        self.assertEqual(wait(replace(failed, reason=SIGN_IN_REQUIRED)), (f"{route}: sign-in required",))
        self.assertEqual(wait(replace(failed, failure=None, stale=False, reason="quota exhausted")),
                         (f"{route}: quota exhausted",))
