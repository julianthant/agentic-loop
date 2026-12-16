import unittest
from unittest.mock import patch

from tests.cli import test_handoff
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
