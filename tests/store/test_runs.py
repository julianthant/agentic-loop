from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.store.runs import (
    list_runs, record_page, record_report, record_run, reserve_run, runner_state, save_bug,
)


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


    def test_incomplete_pages_preserve_the_reservation_and_retry_finishes_once(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        record = run(1) | {"outcome": "fail"}
        pending = {field: record[field] for field in ("id", "sha", "started_at")} | {"deadline": 150}
        self.assertEqual(reserve_run(database, pending), pending)
        ident = pending["id"]
        first_half = b'[{"path": "tests/a",'
        self.assertTrue(record_page(database, ident, 1, first_half))
        with self.assertRaisesRegex(ValueError, "missing red evidence pages"):
            record_run(database, record, pages=2, require_pending=True)
        self.assertEqual(runner_state(database), {"pending": pending, "last_sha": None})
        self.assertEqual(list_runs(database), [])
        self.assertTrue(record_page(database, ident, 1, first_half))
        self.assertTrue(record_page(database, ident, 2, b' "error": "failure"}]'))
        self.assertEqual(record_run(database, record, pages=2, require_pending=True), [])
        self.assertEqual(record_run(database, record, pages=2, require_pending=True), [])
        self.assertEqual(list_runs(database), [
            record | {"red": [{"path": "tests/a", "error": "failure"}], "comparison": None},
        ])
        self.assertEqual(runner_state(database), {"pending": None, "last_sha": record["sha"]})
        self.assertFalse(record_page(database, ident, 1, first_half))

    def test_not_run_retention_does_not_discard_the_last_completed_comparison_base(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        red = [{"path": "file", "error": "failure"}]
        base = run(0) | {"outcome": "fail", "red": red}
        record_run(database, base)
        for number in range(1, 51):
            record_run(database, run(number) | {"outcome": "not run"})
        before = list_runs(database)
        self.assertEqual(len(before), 50)
        self.assertTrue(all(row["outcome"] == "not run" for row in before))

        current = run(51) | {"sha": "b" * 40, "outcome": "fail"}
        pending = {key: current[key] for key in ("id", "sha", "started_at")} | {"deadline": 100}
        self.assertEqual(reserve_run(database, pending), pending)
        self.assertTrue(record_page(database, current["id"], 1,
                                    b'{"red":[{"path":"file","error":"failure"}],"passed":[]}'))
        state, _ = record_report(database, current, pages=1, confirm_deadline=100, confirmation=False)
        self.assertEqual(state, "recorded")
        diff = list_runs(database)[0]["comparison"]
        self.assertEqual(diff["base_sha"], base["sha"])
        self.assertEqual(diff["still_red"], red)
        self.assertEqual(diff["newly_red"], [])

    def test_a_run_kept_for_its_bug_never_becomes_the_comparison_base(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        red = [{"path": "file", "error": "failure"}]
        kept = run(0) | {"outcome": "fail", "red": red}
        record_run(database, kept)
        save_bug(database, 41, [("key", "file")], stage="complete", origin=kept["id"], identity="b" * 12)
        green = run(1) | {"sha": "c" * 40}
        record_run(database, green)
        for number in range(2, 52):
            record_run(database, run(number) | {"outcome": "not run"})
        self.assertIn(kept["id"], [row["id"] for row in list_runs(database)])

        current = run(52) | {"sha": "b" * 40, "outcome": "fail"}
        pending = {key: current[key] for key in ("id", "sha", "started_at")} | {"deadline": 100}
        self.assertEqual(reserve_run(database, pending), pending)
        self.assertTrue(record_page(database, current["id"], 1,
                                    b'{"red":[{"path":"file","error":"failure"}],"passed":[]}'))
        state, _ = record_report(database, current, pages=1, confirm_deadline=100, confirmation=False)
        self.assertEqual(state, "confirming")
