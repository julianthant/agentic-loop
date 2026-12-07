import json
from unittest.mock import patch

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
