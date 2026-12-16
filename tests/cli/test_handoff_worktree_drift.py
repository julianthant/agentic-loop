import unittest
from unittest.mock import patch

from fleet.loop.run import worktree_drift
from fleet.orca.prune import WorktreeDrift
from tests.cli import test_controls as controls
from tests.cli import test_handoff


class HandoffWorktreeDriftTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    allow_successor = controls.ControlsTest.allow_successor
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases
    starts = controls.ControlsTest.starts
    handoff = test_handoff.HandoffTest.handoff
    coder = test_handoff.HandoffTest.coder

    def test_a_coder_handoff_on_a_drifted_worktree_starts_no_successor_until_it_recovers(self):
        self.allow_successor()
        before = self.coder()
        ensure, checkout = self.orca.ensure_worktree, ["spike/a"]

        def drifted(**target):
            if checkout:
                raise WorktreeDrift(target["issue"], target["branch"], checkout, ("/wt/7",))
            return ensure(**target)

        with patch.object(self.orca, "ensure_worktree", side_effect=drifted):
            for _ in range(3):
                self.assertNotEqual(self.handoff()[0], 0)
            self.assertEqual(len(self.starts()), 1)
            [lease] = self.leases()
            self.assertEqual(lease.session.dispatch, before.session.dispatch)
            [flag] = worktree_drift.flags(self.accounts.path)
            self.assertEqual(flag["issue"], 7)
            for named in (flag["branch"], "spike/a", "/wt/7"):
                self.assertIn(named, flag["reason"])
            checkout.clear()
            self.assertEqual(self.handoff()[0], 0)
        incumbent, successor = self.orca.workers
        [lease] = self.leases()
        self.assertEqual(incumbent["dispatchId"], before.session.dispatch)
        self.assertEqual(successor["dispatchId"], lease.session.dispatch)
        self.assertEqual(successor["worktree"], incumbent["worktree"])
        self.assertEqual(list(worktree_drift.flags(self.accounts.path)), [])
