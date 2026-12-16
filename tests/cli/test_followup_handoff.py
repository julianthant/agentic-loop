import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.promote import promotion_brief
from fleet.loop.run.inputs import TrackingError, read_ticket

from tests.cli import test_handoff
from tests.loop.run.support import REPO, row
from tests.loop.run.test_followups import BODY, GRANT, ruling


class FollowUpHandoffTest(unittest.TestCase):
    setUp = test_handoff.HandoffTest.setUp
    allow_successor = test_handoff.HandoffTest.allow_successor
    orca_at = test_handoff.HandoffTest.orca_at
    read_usage = test_handoff.HandoffTest.read_usage
    fleet = test_handoff.HandoffTest.fleet
    leases = test_handoff.HandoffTest.leases
    starts = test_handoff.HandoffTest.starts
    handoff = test_handoff.HandoffTest.handoff
    coder = test_handoff.HandoffTest.coder

    def test_a_handoff_reads_the_grant_the_issue_list_does_not_carry(self):
        self.allow_successor()
        listed = self.tracking.rows[0]
        listed["body"] = BODY
        listed["comments"] = 1
        grant = GRANT.replace("#1", "#7")
        fresh = self.tracking.fresh_issue
        with patch.object(self.tracking, "fresh_issue",
                          side_effect=lambda *args: fresh(*args) | {"comments": [ruling(grant)]}):
            self.coder()
            code, _, err = self.handoff()
        self.assertEqual((code, err), (0, ""))
        first, second = [fields["brief"] for fields in self.starts()]
        for brief in (first, second):
            self.assertIn(grant, brief)
            self.assertNotIn("read-only investigation", brief)

    def investigation(self, comments):
        listed = self.tracking.rows[0]
        return listed | {"body": listed["body"] + "\nOwned paths: none\nStop when: Post a diagnosis.", "comments": comments}

    def hand_off_with(self, **fresh_read):
        self.allow_successor()
        self.coder()
        with patch.object(self.tracking, "fresh_issue", **fresh_read) as read:
            code, _, err = self.handoff()
        read.assert_called_once()
        return code, err

    def assert_not_handed_off(self, reason, **fresh_read):
        code, err = self.hand_off_with(**fresh_read)
        self.assertEqual(code, 1)
        self.assertIn(reason, err)
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual([lease.session.dispatch for lease in self.leases()], ["ctx_1"])

    def test_a_stale_implementation_listing_does_not_hide_a_read_only_investigation(self):
        self.assertEqual(self.hand_off_with(return_value=self.investigation([])), (0, ""))
        first, second = [fields["brief"] for fields in self.starts()]
        self.assertNotIn("read-only investigation", first)
        self.assertIn("This ticket is a read-only investigation", second)
        self.assertNotIn("fleet done --pushed", second)
        self.assertEqual(len(self.leases()), 1)

    def test_a_ticket_closed_since_the_listing_is_not_handed_off(self):
        self.assert_not_handed_off("is not an open issue", return_value=self.tracking.rows[0] | {"state": "closed"})

    def test_a_handoff_stops_when_the_current_ticket_cannot_be_read(self):
        self.assert_not_handed_off("tracking is unavailable", side_effect=TrackingError("tracking is unavailable"))

    def test_an_investigation_without_readable_comments_is_not_handed_off(self):
        self.assert_not_handed_off("no fresh comments",
                                   return_value=self.investigation(None))


class PromotionBriefTest(unittest.TestCase):
    def test_a_hard_tier_successor_gets_the_grant_or_the_read_only_limits(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        project = SimpleNamespace(repository=REPO, root=root)

        def brief(*comments, body=BODY):
            return promotion_brief(project, read_ticket(row(body=body) | {"comments": list(comments)})[1])

        granted, withheld = brief(ruling(GRANT)), brief()
        self.assertIn(GRANT, granted)
        self.assertIn("hand off the pushed head", granted)
        self.assertIn("This ticket is a read-only investigation", withheld)
        self.assertNotIn("hand off the pushed head", withheld)
        self.assertNotIn("investigation", brief(body="Tier: normal\nKind: backend\nBranch: `task/a`"))
