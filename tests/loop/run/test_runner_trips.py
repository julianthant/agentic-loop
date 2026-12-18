from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.loop.run.runner_alerts import BREAKER_KIND, publish_trips
from fleet.store import DecisionsStore
from fleet.store.run_breaker import pending_wakes
from fleet.store.runs import _database

REPO = "example-org/example-app"


class RunnerTripsTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "project.sqlite3"
        self.decisions = DecisionsStore(directory / "accounts.sqlite3")

    def trips(self, *rows):
        with _database(self.database) as connection:
            connection.executemany("INSERT INTO full_suite_trips (id, sha, reason, active) VALUES (?, ?, ?, ?)", rows)

    def publish(self):
        publish_trips(self.decisions, REPO, self.database, 50)

    def listed(self):
        return [row for row in self.decisions.list_decisions() if row.kind == BREAKER_KIND]

    def test_the_latest_active_trip_is_listed_once_with_its_backlog(self):
        self.trips(("trip-1", "a" * 40, "reason 1", 0), ("trip-2", "b" * 40, "reason 2", 1))
        self.publish()
        self.publish()
        [item] = self.listed()
        self.assertEqual((item.message_id, item.sender), (f"{REPO}:full-suite:breaker:trip-2", REPO))
        self.assertIn("reason 2", item.subject)
        self.assertIn("Run trip-2 at " + "b" * 40, item.body)
        self.assertIn("1 older trip", item.body)
        self.assertEqual(pending_wakes(self.database), [])

    def test_a_trip_leaves_the_list_once_a_later_run_is_admitted(self):
        self.trips(("trip-1", "a" * 40, "reason 1", 1))
        self.publish()
        with _database(self.database) as connection:
            connection.execute("UPDATE full_suite_trips SET active = 0")
        self.publish()
        self.assertEqual(self.listed(), [])

    def test_an_inactive_trip_is_not_listed(self):
        self.trips(("trip-1", "a" * 40, "reason 1", 0))
        self.publish()
        self.assertEqual(self.listed(), [])
        self.assertEqual(pending_wakes(self.database), [])
