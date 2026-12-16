import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.promote import promotion_brief
from fleet.loop.run.inputs import read_ticket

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
