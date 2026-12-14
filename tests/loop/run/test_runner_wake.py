from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase

from fleet.orca import OrcaError
from fleet.store.accounts import AccountsStore
from fleet.store.run_breaker import record_not_runs, pending_escalations, pending_wakes
from fleet.store.runs import KEPT, _database, list_runs, record_run
from fleet.tracking.supervise import RunnerWakeError, wake_runner_trips
from tests.loop.run.test_full_suite_comparison import WakeOrca

REPO = "example-org/example-app"
EXIT = "the command could not run (exit 2)"


class RunnerWakeTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "project.sqlite3"
        self.accounts = AccountsStore(directory / "accounts.sqlite3")
        self.orca = WakeOrca()
        self.recorded = 0

    def register(self, terminal):
        self.accounts.record_check("orchestrator", {"terminal": terminal, "checked_at": time()})

    def trip(self, ident="trip-1"):
        with _database(self.database) as connection:
            connection.execute("INSERT INTO full_suite_trips (id, sha, reason, day, active) VALUES (?, ?, ?, NULL, 1)",
                               (ident, "a" * 40, "the full suite could not run; see the run results"))

    def add_run(self, outcome="not run", reason=EXIT):
        self.recorded += 1
        ident = f"run-{self.recorded}"
        record_run(self.database, {"id": ident, "sha": f"{self.recorded:040x}", "started_at": float(self.recorded),
                                   "duration": 1.0, "outcome": outcome, "reason": reason, "red": [], "log": None})
        return ident

    def wake(self, limit=2):
        record_not_runs(self.database, limit)
        wake_runner_trips(self.orca, REPO, self.database, self.accounts)

    def test_the_wake_reaches_the_registered_orchestrator_under_another_title(self):
        self.orca.titles = {"term_app": "app dev-auto orchestrator handoff", "term_other": "orchestrator"}
        self.register("term_app")
        self.trip()
        self.wake()
        [(terminal, text)] = self.orca.deliveries
        self.assertEqual(terminal, "term_app")
        self.assertIn("trip-1", text)
        self.assertEqual(pending_wakes(self.database), [])

    def test_a_missing_orchestrator_raises_and_keeps_the_trip_pending(self):
        self.orca.titles = {"term_tab": "orchestrator"}
        self.trip()
        with self.assertRaisesRegex(RunnerWakeError, "no orchestrator registered"):
            self.wake()
        self.assertEqual(self.orca.deliveries, [])
        self.assertEqual([row["id"] for row in pending_wakes(self.database)], ["trip-1"])

    def test_a_registered_orchestrator_whose_terminal_is_gone_raises_and_keeps_the_trip_pending(self):
        self.register("term_gone")
        self.orca.refuse = True
        self.trip()
        with self.assertRaises(OrcaError):
            self.wake()
        self.assertEqual([row["id"] for row in pending_wakes(self.database)], ["trip-1"])

    def test_consecutive_not_runs_escalate_once_with_the_exit_reason(self):
        self.register("term_app")
        self.add_run("pass", None)
        first = self.add_run()
        self.wake()
        self.assertEqual(self.orca.deliveries, [])
        latest = self.add_run()
        self.wake()
        self.add_run()
        self.wake()
        [(terminal, text)] = self.orca.deliveries
        self.assertEqual(terminal, "term_app")
        self.assertIn(f"Red full-suite run in {REPO}: it has not run 2 times in a row: {EXIT}", text)
        self.assertIn(first, text)
        self.assertIn(latest, text)
        self.assertEqual(pending_escalations(self.database), [])

    def test_a_new_reason_escalates_again_and_a_completed_run_resets_the_streak(self):
        self.register("term_app")
        self.add_run()
        self.add_run()
        self.wake()
        self.add_run(reason="the runner checkout is missing")
        self.wake()
        self.add_run("fail", None)
        self.add_run()
        self.wake()
        self.add_run()
        self.wake()
        texts = [text for _, text in self.orca.deliveries]
        self.assertEqual(len(texts), 3)
        self.assertIn(EXIT, texts[0])
        self.assertIn("not run 3 times in a row: the runner checkout is missing", texts[1])
        self.assertIn(f"not run 2 times in a row: {EXIT}", texts[2])

    def test_the_escalation_threshold_is_configurable(self):
        self.register("term_app")
        for _ in range(3):
            self.add_run()
        self.wake(limit=5)
        self.assertEqual(self.orca.deliveries, [])
        self.add_run()
        self.add_run()
        self.wake(limit=5)
        [(_, text)] = self.orca.deliveries
        self.assertIn("has not run 5 times in a row", text)

    def test_an_undelivered_escalation_stays_pending_until_an_orchestrator_registers(self):
        self.add_run()
        self.add_run()
        with self.assertRaises(RunnerWakeError):
            self.wake()
        self.assertEqual(len(pending_escalations(self.database)), 1)
        self.register("term_app")
        self.wake()
        self.assertEqual(len(self.orca.deliveries), 1)
        self.assertEqual(pending_escalations(self.database), [])

    def test_a_long_identical_streak_alerts_once_at_its_threshold_after_retention_prunes_history(self):
        self.register("term_app")
        for limit in (2, 51):
            with self.subTest(limit=limit):
                self.database = self.database.with_name(f"project-{limit}.sqlite3")
                self.orca = WakeOrca()
                fired = []
                for miss in range(1, 53):
                    self.add_run()
                    self.wake(limit)
                    if len(self.orca.deliveries) > len(fired):
                        fired.append(miss)
                self.assertEqual(len(list_runs(self.database)), KEPT)
                self.assertEqual(fired, [limit])
                self.assertIn(f"has not run {limit} times in a row", self.orca.deliveries[0][1])
