from fleet.store import DecisionsStore
from tests.loop.run.test_full_suite import SUITE, RunnerFixture
from tests.loop.run.test_full_suite_comparison import WakeOrca

EXIT_SUITE = """import sys
from pathlib import Path
mode = Path("mode").read_text()
if mode.startswith("exit"):
    print("collected 12 items")
    print("ERROR tests/backend/storage/process-closure.test.ts")
    print(f"=== 1 error in 0.50s ({mode}) ===")
    sys.exit(int(mode[4:]))
""" + SUITE
EXIT_2 = "the command could not run (exit 2)"
EXIT_3 = "the command could not run (exit 3)"


class FullSuiteNotRunTest(RunnerFixture):
    def setUp(self):
        super().setUp()
        (self.origin / "suite.py").write_text(EXIT_SUITE)
        self.terminal = WakeOrca()
        self.loop.orcas["local"] = self.terminal
        self.loop.accounts.record_check("orchestrator", {"terminal": "term_app", "checked_at": 0})

    def verdict(self, mode, count):
        self.commit(mode)
        run = self.run_until(count)
        self.check()
        self.check()
        return run

    def alerts(self):
        return [text for target, text in self.terminal.deliveries
                if target == "term_app" and text.startswith("Red full-suite run")]

    def items(self):
        return [row for row in DecisionsStore(self.loop.accounts.path).list_decisions()
                if row.kind == "full suite not run"]

    def test_a_second_not_run_alerts_once_with_both_shas_the_reason_logs_and_summary(self):
        first = self.verdict("exit2", 1)
        self.assertEqual((first["outcome"], first["reason"]), ("not run", EXIT_2))
        self.assertEqual((self.alerts(), self.items()), ([], []))

        second = self.verdict("exit2", 2)
        [alert] = self.alerts()
        for value in (first["sha"], second["sha"], EXIT_2):
            self.assertIn(value, alert)
        [item] = self.items()
        self.assertEqual(item.sender, "example-org/example-app")
        for value in (first["sha"], second["sha"], EXIT_2, str(self.dir / first["log"]), str(self.dir / second["log"]),
                      "ERROR tests/backend/storage/process-closure.test.ts", "=== 1 error in 0.50s (exit2) ==="):
            self.assertIn(value, item.body)

        self.verdict("exit2", 3)
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual([row.message_id for row in self.items()], [item.message_id])

    def test_a_new_reason_alerts_again_and_a_pass_clears_the_item_and_the_count(self):
        self.verdict("exit2", 1)
        self.verdict("exit2", 2)
        self.verdict("exit3", 3)
        self.assertEqual(len(self.alerts()), 2)
        self.assertIn(EXIT_3, self.alerts()[-1])
        [item] = self.items()
        self.assertIn(EXIT_3, item.subject)

        self.assertEqual(self.verdict("green", 4)["outcome"], "pass")
        self.assertEqual(self.items(), [])
        self.verdict("exit2", 5)
        self.assertEqual((len(self.alerts()), self.items()), (2, []))
        self.verdict("exit2", 6)
        self.assertEqual(len(self.alerts()), 3)
        [item] = self.items()
        self.assertIn("has not run 2 times in a row", item.subject)
