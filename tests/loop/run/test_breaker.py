from fleet.github.client import GitHubError
from fleet.store.runs import runner_state
from tests.loop.run.filing_support import CONFIG, FilingFixture


class BreakerTest(FilingFixture):
    def config(self, **limits):
        return CONFIG | {"full_suite": CONFIG["full_suite"] | limits}

    def breaker(self):
        return runner_state(self.database, now=self.now).get("breaker")

    def test_command_that_could_not_start_trips_and_next_healthy_run_clears(self):
        run = {"id": "a" * 32, "sha": self.GREEN, "started_at": 0, "duration": 1,
               "outcome": "not run", "reason": "could not start run: No such file or directory", "log": None}
        self.record_unavailable(run)
        self.file()
        self.assertEqual(self.breaker(), {"reason": "the full suite could not run; see the run results"})
        self.assertEqual(self.gh.calls, [])
        self.record(self.RED, [])
        self.file()
        self.assertIsNone(self.breaker())

    def test_total_file_limit_suppresses_new_bugs_and_recovery_comments(self):
        self.green_then_red({"tests/test_a.py": "old failure"})
        self.record(self.LATER, [{"path": "tests/test_b.py", "error": "one"},
                                 {"path": "tests/test_c.py", "error": "two"}],
                    passed=["tests/test_a.py"])
        self.file(self.config(newly_red_limit=1))
        self.assertIn("2 newly red", self.breaker()["reason"])
        self.assertEqual((len(self.gh.created), self.gh.comments()), (1, []))

    def test_daily_cap_is_project_wide_and_clears_at_utc_midnight(self):
        self.now = 86399
        self.green_then_red({"tests/test_a.py": "old failure"})
        self.record(self.LATER, [{"path": "tests/test_b.py", "error": "new failure"}])
        self.file(self.config(daily_ticket_cap=1))
        self.assertIn("daily", self.breaker()["reason"])
        self.assertEqual(len(self.gh.created), 1)
        self.now = 86400
        self.file(self.config(daily_ticket_cap=1))
        self.assertIsNone(self.breaker())
        self.assertEqual(len(self.gh.created), 1)
        self.record(self.MERGE, [{"path": "tests/test_c.py", "error": "another failure"}])
        self.file(self.config(daily_ticket_cap=1))
        self.assertEqual(len(self.gh.created), 2)

    def test_a_run_over_the_remaining_daily_capacity_writes_no_tickets_or_comments(self):
        self.green_then_red({"tests/test_a.py": "old failure"})
        self.record(self.LATER, [{"path": "tests/test_b.py", "error": "one"},
                                 {"path": "tests/test_c.py", "error": "two"}],
                    passed=["tests/test_a.py"])
        self.file(self.config(daily_ticket_cap=2))
        self.assertIn("daily", self.breaker()["reason"])
        self.assertEqual((len(self.gh.created), self.gh.comments()), (1, []))

    def test_a_create_with_a_lost_reply_counts_once_and_can_finish_at_the_cap(self):
        config = self.config(daily_ticket_cap=1)
        self.gh.lose_create = True
        self.record(self.GREEN, [{"path": "tests/test_a.py", "error": "failure"}])
        with self.assertRaises(GitHubError):
            self.file(config)
        self.file(config)
        self.assertIsNone(self.breaker())
        self.assertEqual(runner_state(self.database)["tickets"], [41])
        self.record(self.RED, [{"path": "tests/test_b.py", "error": "new failure"}])
        self.file(config)
        self.assertIn("daily", self.breaker()["reason"])
        self.assertEqual(len(self.gh.created), 1)

    def test_a_retry_of_one_file_does_not_hide_a_different_files_disagreement(self):
        self.record(self.GREEN, [{"path": "tests/test_a.py", "error": "failure"}],
                    passed=["tests/test_b.py"],
                    retry={"tests/test_a.py": None, "tests/test_b.py": "different failure"})
        self.file()
        self.assertIn("disagree", self.breaker()["reason"])
        self.assertEqual(self.gh.calls, [])

    def test_completed_runs_of_the_same_sha_can_disagree(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.record(self.RED, [], passed=["tests/test_a.py"])
        self.record(self.GREEN, [{"path": "tests/test_a.py", "error": "failure"}])
        self.file()
        self.assertIn("disagree", self.breaker()["reason"])
        self.assertEqual(self.gh.calls, [])
