from unittest.mock import patch

from fleet.loop.run.closed import finish_closed
from fleet.store import open_project
from fleet.store.events import ProjectEvents

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH


class MergedSettleTest(LandingCase):
    def closed(self, state="MERGED"):
        pull = {"number": 16, "state": state, "base": {"ref": "main"},
                "head": {"ref": BRANCH, "sha": self.ticket().head_sha, "repo": {"full_name": REPO}}}
        self.tracking.pull_requests["16"] = pull
        self.tracking.rows[0].update(state="closed", pull_request=pull, card={"status": {"name": "Done"}})

    def assert_settled(self):
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
        events = ProjectEvents(self.project.database, REPO).page()
        self.assertEqual([event["text"] for event in events if "merged" in event["text"]], ["PR #16 merged"])

    def test_merge_settles_once_even_when_resource_cleanup_needs_a_retry(self):
        self.approve()
        self.closed()
        with patch("fleet.loop.run.closed.clean_owned", return_value=[("keep worktree", True)]) as cleanup:
            self.check()
            cleanup.assert_called_once()
        self.assert_settled()
        self.check()
        self.assert_settled()

    def test_reconcile_finds_existing_landing_outside_the_issue_sample(self):
        self.approve()
        self.closed()
        ticket = self.tracking.rows.pop()
        self.tracking.issue = self.tracking.fresh_issue = lambda repo, number: ticket
        with (patch("fleet.loop.run.closed.finish_closed", wraps=finish_closed) as cleanup,
              patch("fleet.finish.owned.remove_one")):
            self.check()
            self.check()
            cleanup.assert_called_once()
        self.assert_settled()

    def test_closed_issue_with_open_pull_keeps_push_and_one_decision(self):
        self.review_push()
        self.closed("open")
        for _ in range(2):
            flags = [flag for flag in self.check()["decisions"] if flag.get("issue") == 1]
            self.assertEqual([flag["reason"] for flag in flags], ["Issue #1 is closed but PR #16 is open"])
            self.assertEqual(self.ticket().state, "push")
        self.closed()
        with patch("fleet.finish.owned.remove_one"):
            self.check()
        self.assert_settled()

    def test_parked_coder_cleanup_cannot_keep_a_merged_round_in_flight(self):
        self.approve()
        self.closed()
        with patch("fleet.loop.run.closed.parking.close", side_effect=OSError("host unavailable")) as close:
            self.check()
            close.assert_called_once()
        self.assert_settled()

    def test_a_different_merged_head_does_not_retire_the_round(self):
        self.approve()
        self.closed()
        self.tracking.pull_requests["16"]["head"]["sha"] = self.reviewed
        with patch("fleet.loop.run.closed.clean_owned") as cleanup:
            self.check()
            cleanup.assert_not_called()
        self.assertEqual(self.ticket().state, "landing")
