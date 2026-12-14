from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase

from fleet.store.accounts import AccountsStore
from fleet.store.run_breaker import pending_wakes
from fleet.store.runs import _database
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
