from unittest.mock import patch

from fleet.github.checkout import git
from fleet.github.client import GitHubError
from fleet.store.runs import list_runs, runner_state
from tests.loop.run.filing_support import CONFIG, REPO, FilingFixture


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

    def test_the_same_regression_can_file_after_the_cap_resets(self):
        config = self.config(daily_ticket_cap=1)
        self.green_then_red({"tests/test_a.py": "old failure"})
        red = [{"path": "tests/test_b.py", "error": "persisting failure"}]
        self.record(self.LATER, red, passed=["tests/test_a.py"])
        self.file(config)
        self.assertIn("daily", self.breaker()["reason"])
        self.assertEqual((len(self.gh.created), self.gh.comments()), (1, []))
        self.now = 86400
        old_red = {"path": "tests/test_a.py", "error": "old failure"}
        self.record(self.MERGE, [old_red, *red])
        comparison = list_runs(self.database)[0]["comparison"]
        self.assertEqual(comparison["base_sha"], self.RED)
        self.assertEqual(comparison["still_red"], [old_red])
        entry, = comparison["newly_red"]
        self.assertEqual((entry["path"], entry["last_green_sha"], entry["status"]),
                         ("tests/test_b.py", self.GREEN, "confirmed"))
        self.file(config)
        self.assertEqual(len(self.gh.created), 2)
        self.assertIn("tests/test_b.py", self.gh.created[-1]["body"])

    def test_a_regression_suppressed_by_the_file_limit_can_file_when_the_run_fits(self):
        config = self.config(newly_red_limit=1)
        self.record(self.GREEN, [], passed=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"])
        self.file()
        red = [{"path": "tests/test_a.py", "error": "failure"}]
        self.record(self.RED, red + [{"path": "tests/test_b.py", "error": "other failure"}],
                    passed=["tests/test_c.py"])
        self.file(config)
        self.assertIn("2 newly red", self.breaker()["reason"])
        self.assertEqual(self.gh.created, [])
        self.record(self.LATER, red, passed=["tests/test_b.py"])
        comparison = list_runs(self.database)[0]["comparison"]
        self.assertEqual(comparison["base_sha"], self.GREEN)
        self.assertEqual(comparison["newly_green"], [])
        self.file(config)
        bug, = self.gh.created
        self.assertIn("tests/test_a.py", bug["body"])
        self.record(self.MERGE, [{"path": "tests/test_c.py", "error": "another failure"}])
        entry, = list_runs(self.database)[0]["comparison"]["newly_red"]
        self.assertEqual((entry["path"], entry["last_green_sha"]), ("tests/test_c.py", self.GREEN))

    def test_rejected_evidence_does_not_replace_the_retained_baseline_or_last_green_sha(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.file()
        self.record(self.RED, [])
        self.file()
        self.record(self.GREEN, [{"path": "tests/test_b.py", "error": "disagrees"}])
        self.file()
        self.assertIn("disagree", self.breaker()["reason"])
        for number in range(50):
            self.record_unavailable({
                "id": f"{1000 + number:032x}", "sha": f"{1000 + number:040x}",
                "started_at": number, "duration": 1, "outcome": "not run", "reason": None, "log": None,
            })
            self.file()
        self.record(self.LATER, [{"path": "tests/test_a.py", "error": "regression"},
                                 {"path": "tests/test_b.py", "error": "disagrees"}])
        diff = list_runs(self.database)[0]["comparison"]
        self.assertEqual(diff["base_sha"], self.RED)
        self.assertEqual([(row["path"], row["last_green_sha"]) for row in diff["newly_red"]],
                         [("tests/test_a.py", self.GREEN), ("tests/test_b.py", None)])

    def test_disagreement_does_not_record_a_green_result(self):
        self.record(self.GREEN, [], passed=["tests/test_a.py"])
        self.file()
        self.record(self.RED, [], passed=["tests/test_c.py"])
        self.file()
        self.record(self.GREEN, [], passed=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"])
        self.file()
        self.assertIn("disagree", self.breaker()["reason"])
        self.record(self.LATER, [{"path": "tests/test_b.py", "error": "failure"},
                                 {"path": "tests/test_c.py", "error": "failure"}])
        comparison = list_runs(self.database)[0]["comparison"]
        self.assertEqual(comparison["base_sha"], self.RED)
        self.assertEqual([(row["path"], row["last_green_sha"]) for row in comparison["newly_red"]],
                         [("tests/test_b.py", None), ("tests/test_c.py", self.RED)])

    def test_a_create_after_midnight_uses_the_day_of_the_issue_post(self):
        config = self.config(daily_ticket_cap=1)
        self.now = 86399
        self.record(self.GREEN, [{"path": "tests/test_a.py", "error": "first cause"}])
        original = self.loop.tracking.milestones

        def milestones(repo):
            self.now = 86400
            return original(repo)

        self.loop.tracking.milestones = milestones
        self.file(config)
        self.record(self.RED, [{"path": "tests/test_b.py", "error": "second cause"}])
        self.file(config)
        self.assertIn("daily", self.breaker()["reason"])
        self.assertEqual(self.gh.names().count(f"POST repos/{REPO}/issues"), 1)

    def test_a_failed_admission_keeps_its_capacity_through_rollover(self):
        config = self.config(daily_ticket_cap=1)
        self.now = 86399
        self.record(self.GREEN, [{"path": "tests/test_a.py", "error": "first cause"}])
        def missing_revision(root, *args):
            if args == ("cat-file", "-e", f"{self.GREEN}^{{commit}}"):
                return 1, ""
            return git(root, *args)

        with patch("fleet.loop.run.filing.git", missing_revision):
            with self.assertRaises(GitHubError):
                self.file(config)
            self.now = 86400
            self.record(self.RED, [{"path": "tests/test_b.py", "error": "second cause"}])
            with self.assertRaises(GitHubError):
                self.file(config)
        self.assertIn("daily", self.breaker()["reason"])
        self.file(config)
        bug, = self.gh.created
        self.assertIn("tests/test_a.py", bug["body"])
