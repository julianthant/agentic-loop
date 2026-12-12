from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run import landing, rounds
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.log import LoopLog
from fleet.store.tickets import TicketRound

from .support import REPO, LoopCase


class PendingFailureTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = []
        self.loop.log_actions = LoopLog(self.dir).actions
        self.pending = TicketRound(REPO, 7, "ci_failed", "1" * 40, "task/a", "/worktree", 3,
                                   "normal", self.clock.now, "mac", "dispatch", "terminal", None, None)

    def watch(self, *states):
        rounds.watch_pending(self.loop, self.project, states)
        self.jobs.wait(5)
        self.check()

    def test_each_distinct_pending_and_landing_failure_is_logged_once_until_success(self):
        push = replace(self.pending, state="push", issue=8)
        outage = TrackingError("tracking GET issues: timed out")
        changed = TrackingError("private diagnostic")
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
        self.assertNotIn("private diagnostic", "\n".join(lines))
        self.assertEqual(sum(f"{REPO}#8 round push " in line and "TrackingError" in line for line in lines), 1)
