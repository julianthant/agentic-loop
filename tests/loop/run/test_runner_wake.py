from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fleet.orca import OrcaError
from fleet.store.accounts import AccountsStore
from fleet.store.run_breaker import pending_escalations, pending_wakes
from fleet.store.runs import _database, record_run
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
        self.count = 0

    def register(self, terminal):
        self.accounts.record_check("orchestrator", {"terminal": terminal, "checked_at": 0})

    def trip(self, ident="trip-1"):
        with _database(self.database) as connection:
            connection.execute("INSERT INTO full_suite_trips (id, sha, reason, day, active) VALUES (?, ?, ?, NULL, 1)",
                               (ident, "a" * 40, "the full suite could not run; see the run results"))

    def run(self, outcome="not run", reason=EXIT):
        self.count += 1
        ident = f"run-{self.count}"
        record_run(self.database, {"id": ident, "sha": f"{self.count:040x}", "started_at": float(self.count),
                                   "duration": 1.0, "outcome": outcome, "reason": reason, "red": [], "log": None})
        return ident

    def wake(self, **options):
        wake_runner_trips(self.orca, REPO, self.database, self.accounts, **options)

    def sends(self):
        return [fields["args"] for method, fields in self.orca.calls
                if method == "call" and fields["args"][:2] == ("terminal", "send")]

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

    def test_three_consecutive_not_runs_escalate_once_with_the_exit_reason(self):
        self.register("term_app")
        self.run("pass", None)
        self.run()
        self.run()
        self.wake()
        self.assertEqual(self.sends(), [])
        latest = self.run()
        self.wake()
        self.run()
        self.wake()
        [(terminal, text)] = self.orca.deliveries
        self.assertEqual(terminal, "term_app")
        self.assertIn(f"has not run 3 times in a row in {REPO}", text)
        self.assertIn(EXIT, text)
        self.assertIn(latest, text)
        self.assertEqual(pending_escalations(self.database), [])

    def test_a_completed_run_ends_the_streak_and_a_new_streak_escalates_again(self):
        self.register("term_app")
        for _ in range(3):
            self.run()
        self.wake()
        self.run("fail", None)
        for _ in range(3):
            self.run(reason="the runner checkout is missing")
        self.wake()
        first, second = (text for _, text in self.orca.deliveries)
        self.assertIn(EXIT, first)
        self.assertIn("the runner checkout is missing", second)

    def test_the_escalation_threshold_is_configurable(self):
        self.register("term_app")
        for _ in range(3):
            self.run()
        self.wake(not_run_limit=5)
        self.assertEqual(self.orca.deliveries, [])
        self.run()
        self.run()
        self.wake(not_run_limit=5)
        [(_, text)] = self.orca.deliveries
        self.assertIn("has not run 5 times in a row", text)

    def test_an_undelivered_escalation_stays_pending_until_an_orchestrator_registers(self):
        for _ in range(3):
            self.run()
        with self.assertRaises(RunnerWakeError):
            self.wake()
        self.assertEqual(len(pending_escalations(self.database)), 1)
        self.register("term_app")
        self.wake()
        self.assertEqual(len(self.orca.deliveries), 1)
        self.assertEqual(pending_escalations(self.database), [])
