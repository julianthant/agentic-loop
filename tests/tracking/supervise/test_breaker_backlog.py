from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase

from fleet.orca import OrcaError
from fleet.store.accounts import AccountsStore
from fleet.store.run_breaker import pending_escalations, pending_wakes, record_not_runs
from fleet.store.runs import _database, record_run
from fleet.tracking.supervise import wake_runner_trips
from tests.loop.run.test_full_suite_comparison import WakeOrca
from tests.tracking.supervise.test_supervise import REPO


class BreakerBacklogTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "project.sqlite3"
        self.accounts = AccountsStore(directory / "accounts.sqlite3")
        self.accounts.record_check("orchestrator", {"terminal": "term_app", "checked_at": time()})
        self.orca = WakeOrca()

    def trips(self, count):
        with _database(self.database) as connection:
            connection.executemany(
                "INSERT INTO full_suite_trips (id, sha, reason, active) VALUES (?, ?, ?, ?)",
                [(f"trip-{i}", f"{i:040x}", f"reason {i}", i == 1) for i in range(count, 0, -1)])

    def wake(self):
        wake_runner_trips(self.orca, REPO, self.database, self.accounts)

    def test_one_wake_covers_all_pending_trips_in_insertion_order(self):
        self.trips(79)
        self.wake()
        [(_, text)] = self.orca.deliveries
        self.assertIn(f"reason 1. Run trip-1 at {1:040x}.", text)
        self.assertIn("78 older trips", text)
        self.assertEqual(pending_wakes(self.database), [])
        self.wake()
        self.assertEqual(len(self.orca.deliveries), 1)

    def test_single_trip_keeps_its_original_wake(self):
        self.trips(1)
        self.wake()
        self.assertEqual(self.orca.deliveries, [
            ("term_app", f"Full-suite circuit breaker in {REPO}: reason 1. Run trip-1 at {1:040x}.")])

    def test_each_backlog_settles_independently_even_when_a_reply_is_lost(self):
        self.trips(2)
        for i in range(1, 10):
            passed = i % 3 == 1
            record_run(self.database, {"id": f"run-{i}", "sha": f"{i:040x}", "started_at": float(i),
                                       "duration": 1.0, "outcome": "pass" if passed else "not run",
                                       "reason": None if passed else "offline", "red": [], "log": None})
        record_not_runs(self.database, 2)
        self.orca.lose_reply = True
        with self.assertRaises(OrcaError):
            self.wake()
        [(_, trip), (_, alert)] = self.orca.deliveries
        self.assertIn("1 older trip.", trip)
        self.assertIn("Runs run-8", alert)
        self.assertIn("and run-9", alert)
        self.assertIn("2 older escalations", alert)
        self.assertEqual(pending_escalations(self.database), [])
        self.assertEqual(len(pending_wakes(self.database)), 2)
        self.wake()
        self.assertEqual(pending_wakes(self.database), [])
        self.assertEqual(len(self.orca.deliveries), 2)
