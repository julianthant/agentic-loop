from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.store.runs import list_runs, record_run


def run(number):
    return {"id": f"{number:032x}", "sha": "a" * 40, "started_at": number, "duration": 1, "outcome": "pass",
            "reason": None, "red": [], "log": f"runner/{number:032x}.log"}


class RunsTest(TestCase):
    def test_the_last_fifty_runs_are_kept_and_dropped_logs_are_named(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        dropped = [location for number in range(52) for location in record_run(database, run(number))]
        self.assertEqual(dropped, [run(0)["log"], run(1)["log"]])
        self.assertEqual([row["started_at"] for row in list_runs(database)], list(range(51, 1, -1)))
        self.assertEqual(record_run(database, run(51)), [])
        self.assertEqual(len(list_runs(database)), 50)
