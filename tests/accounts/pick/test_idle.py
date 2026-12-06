import unittest

from fleet.accounts.pick import pick_seat
from fleet.config.machine import DEFAULT_TIERS
from fleet.store.accounts import AccountKey, AccountUsage, UsageWindow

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
