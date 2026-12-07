import unittest
from dataclasses import replace
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from fleet.accounts.pick import READ_FAILING_AGE, pick_from_stores, pick_seat
from fleet.config.machine import DEFAULT_SESSIONS, DEFAULT_TIERS
from fleet.store import Lease, LeaseSession
from fleet.store.accounts import AccountKey, AccountsStore, AccountUsage, Unreachable, UsageReading, UsageWindow

NOW = 1_000


def account(name, *, used=0):
    return AccountUsage(AccountKey("host", "codex", name), True, None,
                        (UsageWindow("session", used, None),), NOW, NOW, False, None)


def seat_lease(issue, pick):
    session = LeaseSession("pending", "pending", pick.account.host, pick.account.account, pick.route, "normal")
    return Lease(issue, "coder", "owner/repo", "Coding", None, session, 0, NOW, NOW, None, 0)


def batch(accounts, count, limits=None):
    leases, picks = [], []
    for issue in range(count):
        pick = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, leases, now=NOW, limits=limits)
        picks.append(pick)
        if pick.account is not None:
            leases.append(seat_lease(issue, pick))
    return picks, Counter(pick.account.account for pick in picks if pick.account is not None)


class DefaultCapTests(unittest.TestCase):
    def test_an_account_with_no_configured_cap_stops_at_the_default_ceiling(self):
        picks, spread = batch([account("uncapped")], DEFAULT_SESSIONS + 3)
        self.assertEqual(spread, {"uncapped": DEFAULT_SESSIONS})
        self.assertEqual(picks[-1].wait_reasons[0], f"{DEFAULT_TIERS['normal'][0]}: no free sessions")

    def test_a_configured_cap_still_wins_over_the_default(self):
        _, spread = batch([account("raised")], DEFAULT_SESSIONS + 3, {"raised": {"sessions": DEFAULT_SESSIONS + 2}})
        self.assertEqual(spread, {"raised": DEFAULT_SESSIONS + 2})


class BatchSpreadTests(unittest.TestCase):
    def test_a_batch_of_restarts_spreads_round_robin_over_equal_accounts(self):
        _, spread = batch([account("a"), account("b"), account("c")], 6, {name: {"sessions": 10} for name in "abc"})
        self.assertEqual(spread, {"a": 2, "b": 2, "c": 2})

    def test_a_batch_weights_seats_by_remaining_usage(self):
        limits = {name: {"sessions": 10} for name in ("fresh", "half")}
        _, spread = batch([account("fresh", used=0), account("half", used=50)], 6, limits)
        self.assertEqual(spread, {"fresh": 4, "half": 2})

    def test_a_batch_reaches_an_idle_account_even_with_little_usage_left(self):
        limits = {name: {"sessions": 10} for name in ("fresh", "low")}
        _, spread = batch([account("fresh", used=0), account("low", used=90)], 6, limits)
        self.assertEqual(spread, {"fresh": 5, "low": 1})

    def test_an_in_flight_start_from_an_earlier_sweep_does_not_count_as_this_batch_turn(self):
        accounts = [account("fresh", used=0), account("low", used=90)]
        limits = {name: {"sessions": 10} for name in ("fresh", "low")}
        earlier = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, [], now=NOW, limits=limits)
        leases = [replace(seat_lease(0, earlier), started_at=NOW - 30)]
        picks = [pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, leases, now=NOW, limits=limits)]
        leases.append(seat_lease(1, picks[0]))
        picks.append(pick_seat("normal", "backend", "coder", DEFAULT_TIERS, accounts, leases, now=NOW, limits=limits))
        self.assertEqual([pick.account.account for pick in picks], ["fresh", "low"])


class FailingReadTests(unittest.TestCase):
    def test_an_account_whose_reading_stopped_advancing_takes_no_new_seat_until_it_reads_again(self):
        frozen = AccountUsage(AccountKey("host", "codex", "frozen"), True, None,
                              (UsageWindow("session", 0, None),), NOW - READ_FAILING_AGE - 60, NOW, False, None)
        pick = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, [frozen], (), now=NOW)
        self.assertIsNone(pick.account)
        self.assertEqual(pick.wait_reasons[0], f"{DEFAULT_TIERS['normal'][0]}: usage read failing: 11m")
        fresh = pick_seat("normal", "backend", "coder", DEFAULT_TIERS, [account("frozen")], (), now=NOW)
        self.assertEqual(fresh.account, frozen.key)


class StoredAgeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = AccountsStore(Path(directory.name) / "accounts.sqlite3")
        self.key = AccountKey("host", "codex", "stored")
        self.machine = {"tiers": DEFAULT_TIERS, "limits": {}}

    def reason(self, now):
        pick = pick_from_stores("normal", "backend", "coder", self.machine, self.store, [], now=now)
        self.assertIsNone(pick.account)
        return pick.wait_reasons[0].split(": ", 1)[1]

    def test_a_stored_reading_past_ten_minutes_names_the_failing_read_before_the_stale_flag(self):
        self.store.record_pass({self.key: UsageReading(NOW, (UsageWindow("session", 0, None),))}, now=NOW)
        self.assertEqual(self.reason(NOW + 16 * 60), "usage read failing: 16m")
        self.store.record_pass({self.key: None}, now=NOW + 11 * 60)
        self.assertEqual(self.reason(NOW + 11 * 60), "usage read failing: 11m")

    def test_an_unreachable_hold_keeps_its_own_reason(self):
        self.store.record_pass({self.key: UsageReading(NOW, (UsageWindow("session", 0, None),))}, now=NOW)
        self.store.record_pass({self.key: Unreachable(NOW + 60)}, now=NOW + 60)
        self.assertEqual(self.reason(NOW + 16 * 60), "unreachable")


if __name__ == "__main__":
    unittest.main()
