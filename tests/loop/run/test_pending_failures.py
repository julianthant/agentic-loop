from dataclasses import replace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run import landing, rounds
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.jobs import Jobs
from fleet.loop.run.log import LoopLog
from fleet.store.accounts import AccountsStoreError
from fleet.store.tickets import TicketRound
from fleet.tracking.api import Tracking

from .support import REPO, Clock, LoopCase


class PendingFailureTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = []
        self.api = Tracking({}, None, accounts_database=self.accounts.path)
        self.loop.log = LoopLog(self.dir)
        self.loop.log_actions = self.loop.log.actions
        self.pending = TicketRound(REPO, 7, "ci_failed", "1" * 40, "task/a", "/worktree", 3,
                                   "normal", self.clock.now, "mac", "dispatch", "terminal", None, None)

    def watch(self, *states):
        rounds.watch_pending(self.loop, self.project, states)
        self.jobs.wait(5)
        self.check()

    def check_again(self):
        self.clock.now += 0.25
        self.check()

    def loop_response(self):
        response = self.api.read("loop", None, None)
        self.assertEqual(response["result"]["checked_at"], self.clock.now)
        return response

    def pending_actions(self):
        return [item for item in self.loop_response()["result"]["actions"] if item["issue"] == 7]

    def test_worker_logs_once_even_when_snapshot_fails_and_private_details_change(self):
        def failures():
            lines = [line for path in (self.dir / "loop-logs").glob("*.log") for line in path.read_text().splitlines()]
            return [line for line in lines if "#7 round ci_failed loop: failed: TrackingError: timed out at <path>" in line]

        errors = [TrackingError("timed out at /private/first"), TrackingError("timed out at /private/second")]
        with patch.object(self.tracking, "issue", side_effect=errors) as read:
            rounds.watch_pending(self.loop, self.project, [self.pending])
            self.jobs.wait(5)
            self.assertEqual(len(failures()), 1)
            with patch.object(self.accounts, "record_check", side_effect=AccountsStoreError("snapshot failed")), \
                    self.assertRaisesRegex(AccountsStoreError, "snapshot failed"):
                self.check()
            self.check_again()
            self.assertEqual(len(failures()), 1)
            self.clock.now += 60
            self.watch(self.pending)
            self.assertEqual(read.call_count, 2)
            self.assertEqual(len(failures()), 1)

    def test_distinct_failures_survive_retries_and_recovery_before_first_check(self):
        errors = [TrackingError("tracking GET issues: timed out"), ValueError("private diagnostic"), {}]
        with patch.object(self.tracking, "issue", side_effect=errors) as read:
            for delay in (0, 60, 120):
                self.clock.now += delay
                rounds.watch_pending(self.loop, self.project, [self.pending])
                self.jobs.wait(5)
            self.assertEqual(read.call_count, 3)
        self.check()
        self.check()
        lines = [line for path in (self.dir / "loop-logs").glob("*.log") for line in path.read_text().splitlines()]
        failures = [line for line in lines if f"{REPO}#7 round ci_failed " in line]
        self.assertEqual(len(failures), 2)
        self.assertEqual(sum("TrackingError" in line for line in failures), 1)
        self.assertEqual(sum("ValueError" in line for line in failures), 1)

    def test_each_distinct_pending_and_landing_failure_is_logged_once_until_success(self):
        push = replace(self.pending, state="push", issue=8)
        outage = TrackingError("tracking GET issues: timed out")
        changed = TrackingError("timed out at /private/diagnostic")
        with patch.object(self.tracking, "issue", side_effect=[outage, outage, changed, outage, {}, outage]), \
                patch.object(landing, "advance", side_effect=outage):
            for delay in (0, 60, 120, 240, 480, 0):
                self.clock.now += delay
                self.watch(self.pending, push)
                self.check()

        lines = [line for path in (self.dir / "loop-logs").glob("*.log") for line in path.read_text().splitlines()]
        failures = [line for line in lines if f"{REPO}#7 round ci_failed " in line]
        self.assertEqual(len(failures), 3)
        self.assertTrue(all("TrackingError" in line for line in failures))
        self.assertNotIn("/private/diagnostic", "\n".join(lines))
        self.assertIn(f"{REPO}#7 round ci_failed loop: failed: TrackingError: timed out at <path>", "\n".join(lines))
        self.assertEqual(sum(f"{REPO}#8 round push " in line and "TrackingError" in line for line in lines), 1)

    def test_private_landing_output_is_absent_from_loop_api_and_log(self):
        push = replace(self.pending, state="push")
        error = GitHubError("git fetch failed: private diagnostic\n/private/worktree")
        with patch.object(rounds, "plan", return_value=([push], [], [])), \
                patch.object(landing, "advance", side_effect=error):
            self.check()
            self.check_again()
        response = self.loop_response()
        [action] = [item for item in response["result"]["actions"] if item["issue"] == 7]
        self.assertIn("GitHubError: git fetch failed", action["state"])
        self.assertIn("retry_at", action)
        log = "".join(path.read_text() for path in (self.dir / "loop-logs").glob("*.log"))
        self.assertIn("#7 round push loop: failed: GitHubError", log)
        for private in ("private diagnostic", "/private/worktree"):
            self.assertNotIn(private, str(response))
            self.assertNotIn(private, log)

    def test_loop_api_drops_removed_round_and_replaced_landing_head_but_logs_both_failures(self):
        push = replace(self.pending, state="push", issue=8)
        replacement = replace(push, head_sha="2" * 40)
        error = TrackingError("tracking GET issues: timed out")
        with patch.object(self.tracking, "issue", side_effect=error), \
                patch.object(landing, "advance", side_effect=[error, None, None, None]) as advance:
            rounds.watch_pending(self.loop, self.project, [self.pending, push])
            self.jobs.wait(5)
            with patch.object(rounds, "plan", return_value=([replacement], [], [])):
                self.check_again()
                self.assertEqual(advance.call_args_list[1].args[-1], replacement)
                for _ in range(2):
                    self.check_again()
                    actions = self.loop_response()["result"]["actions"]
                    self.assertFalse([item for item in actions if item["issue"] in (7, 8)])
        lines = [line for path in (self.dir / "loop-logs").glob("*.log") for line in path.read_text().splitlines()]
        for job in ("#7 round ci_failed", "#8 round push"):
            self.assertEqual(sum(job in line and "TrackingError" in line for line in lines), 1)

    def test_issue_list_outage_keeps_retry_until_a_successful_check_removes_the_round(self):
        with patch.object(rounds, "plan", return_value=([self.pending], [], [])), \
                patch.object(self.tracking, "issue", side_effect=TrackingError("tracking GET issues: timed out")):
            started = self.clock.now
            self.check()
            self.check_again()
        [waiting] = self.pending_actions()
        self.assertIn("retry_at", waiting)
        self.clock.now = started + 59
        with patch.object(self.tracking, "issues", side_effect=TrackingError("issue list unavailable")):
            self.check()
            self.assertEqual(self.pending_actions(), [waiting])
        self.check_again()
        self.assertLess(self.clock.now, started + 60)
        self.assertEqual(self.pending_actions(), [])

    def test_loop_api_shows_backoff_until_each_retry_and_clears_after_recovery(self):
        timer = Clock(100)
        self.jobs = self.loop.jobs = Jobs(clock=timer, wall_clock=self.clock)
        self.addCleanup(self.jobs.wait, 5)

        error = TrackingError("tracking has no fresh runs")
        with patch.object(self.tracking, "issue", side_effect=[error] * 6 + [{}]) as read, \
                patch.object(rounds, "plan", return_value=([self.pending], [], [])):
            for attempt, delay in enumerate((60, 120, 240, 480, 900, 900), 1):
                self.check()
                deadline = self.clock.now + delay
                self.check_again()
                [failure] = self.pending_actions()
                self.assertEqual(failure["retry_at"], deadline)
                self.assertIn("TrackingError: tracking has no fresh runs", failure["state"])
                timer.now += delay - 1
                self.clock.now = deadline - 1
                self.check()
                self.assertEqual(read.call_count, attempt)
                [waiting] = self.pending_actions()
                self.assertEqual(waiting["retry_at"], deadline)
                self.assertIn("TrackingError: tracking has no fresh runs", waiting["state"])
                timer.now += 1
                self.clock.now += 1
            self.check()
            self.assertEqual(read.call_count, 7)
            self.assertEqual(self.pending_actions(), [])
