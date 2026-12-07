import json
from unittest.mock import patch

from fleet.loop.run.inputs import TrackingError
from fleet.store import LeaseSession, open_project
from tests.cli.controls_support import OPUS, REPO, ControlsCase

REQUEUED = [(7, "step", "Waiting for operator availability"), (7, "stage", "Queued"), (7, "status", "Todo")]
ARGS = ("release", "7", "--reason", "Waiting for operator availability")


class ReleaseTest(ControlsCase):
    def test_manual_release_requeues_the_ticket_closes_both_roles_and_posts_the_reason(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        with open_project(self.database) as store:
            store.open_lease(7, "reviewer", repository=REPO, stage="Reviewing",
                             session=LeaseSession("review-dispatch", "review-pane", "mac", "acct-claude",
                                                  OPUS, "normal"))
        with patch("fleet.cli.release.GitHub", autospec=True) as github:
            code, out, error = self.fleet(*ARGS)
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(out)["released"], ["coder", "reviewer"])
            self.assertEqual(self.fleet(*ARGS)[0], 0)
            github.return_value.comment.assert_called_once_with(REPO, 7, "Fleet release: Waiting for operator availability")
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.live_workers(), [])
        self.assertIn(("stop_worker", {"dispatch": "review-dispatch", "terminal": "review-pane"}), self.orca.calls)
        self.assertEqual(self.tracking.cards[-3:], REQUEUED)

    def test_release_requeues_a_held_card_whose_sessions_already_ended(self):
        with patch("fleet.cli.release.GitHub", autospec=True) as github:
            code, out, error = self.fleet(*ARGS)
        self.assertEqual((code, error, json.loads(out)["released"]), (0, "", []))
        github.return_value.comment.assert_not_called()
        self.assertEqual(self.tracking.cards, REQUEUED)

    def test_a_retry_finishes_the_card_after_a_failed_write(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        written = self.tracking.write_card

        def fail_stage_once(repo, number, field, value):
            if field == "stage" and not getattr(self, "failed", False):
                self.failed = True
                raise TrackingError("tracking API unavailable")
            written(repo, number, field, value)

        with patch("fleet.cli.release.GitHub", autospec=True) as github, \
                patch.object(self.tracking, "write_card", fail_stage_once):
            self.assertNotEqual(self.fleet(*ARGS)[0], 0)
            self.assertEqual(self.leases(), [])
            self.assertEqual(self.fleet(*ARGS)[0], 0)
            github.return_value.comment.assert_called_once()
        self.assertEqual(self.tracking.cards[-3:], REQUEUED)
