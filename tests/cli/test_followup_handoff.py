import unittest
from unittest.mock import patch

from tests.cli.test_handoff import HandoffTest as Handoff
from tests.loop.run.test_followups import BODY, GRANT, ruling


class FollowUpHandoffTest(unittest.TestCase):
    setUp = Handoff.setUp
    allow_successor = Handoff.allow_successor
    orca_at = Handoff.orca_at
    read_usage = Handoff.read_usage
    fleet = Handoff.fleet
    leases = Handoff.leases
    starts = Handoff.starts
    handoff = Handoff.handoff
    coder = Handoff.coder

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
