from unittest.mock import patch

from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.log import LoopLog
from fleet.store import open_project

from .test_review_rounds import ReviewCase

TIMEOUT = "tracking GET issues: HTTP Error 504: issue read timed out waiting for issue details and links (#1)"


class VerdictTimeoutTest(ReviewCase):
    def stall(self, verdict):
        self.green()
        self.assertTrue(self.verdict(verdict)["accepted"])
        self.loop.log_actions = LoopLog(self.dir).actions
        self.enterContext(patch.object(self.tracking, "fresh_issue", side_effect=TrackingError(TIMEOUT)))

    def test_retries_next_check_and_reports_each_timeout_even_when_push_settles(self):
        self.stall("PUSH")
        self.check()
        self.assertEqual(self.reviewer().stage, "Verdict")
        self.check()
        self.assertEqual((self.ticket().state, self.leases()), ("push", []))
        self.comment.assert_called_once()
        self.check()
        [path] = (self.dir / "loop-logs").glob("*.log")
        failures = [line for line in path.read_text().splitlines() if "#1 verdict stop reviewer: failed" in line]
        self.assertEqual(len(failures), 3)
        for attempt, line in enumerate(failures, 1):
            self.assertIn(f"attempt {attempt}", line)
            self.assertIn(TIMEOUT, line)

    def test_fix_routes_once_after_exit(self):
        self.stall("FIX")
        self.check()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, self.leases()), ("fix", 1, []))
        self.comment.assert_called_once()

    def test_timeout_cannot_substitute_for_a_missing_event(self):
        self.stall("PUSH")
        with open_project(self.project.database) as store:
            store._connection.execute("DELETE FROM events WHERE kind = 'verdict_posted'")
            store._connection.commit()
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().stage, "Verdict")
        self.comment.assert_not_called()

    def test_timeout_cannot_substitute_for_a_missing_verdict(self):
        self.stall("PUSH")
        with open_project(self.project.database) as store:
            store._connection.execute("DELETE FROM verdicts")
            store._connection.commit()
        self.check()
        self.check()
        self.assertEqual(self.ticket().state, "reviewing")
        self.comment.assert_not_called()

    def test_detail_fallback_still_holds_a_conflicting_comment(self):
        self.stall("PUSH")
        self.tracking.rows[0]["comments"] = [{"body": f"REVIEW VERDICT: FIX {self.reviewer().commit}",
                                             "author_association": "OWNER", "html_url": "https://github.test/c/2"}]
        self.check()
        self.check()
        self.assertIn("disagree", self.ticket().blocked)
        self.comment.assert_not_called()
