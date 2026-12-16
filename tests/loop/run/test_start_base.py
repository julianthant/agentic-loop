from unittest.mock import patch

from fleet.loop.decide import Action
from fleet.loop.run import actions, rounds
from fleet.orca import OrcaError
from fleet.store import SessionMismatch, coder_sessions, open_project

from .support import ROUTE, LoopCase
from . import test_actions
from .test_rounds import RoundCase, run


class ColdStartBaseTest(LoopCase):
    start = test_actions.LoopStartAdmissionTest.start

    def test_missing_commit_refuses_before_launch_and_can_retry(self):
        with patch.object(actions, "git", return_value=(1, "missing")):
            with self.assertRaisesRegex(OrcaError, "destination HEAD"):
                self.start()
        self.assertEqual((self.orcas["mac"].workers, self.leases()), ([], []))
        self.start("bbb")
        self.assertEqual(len(self.leases()), 1)

    def test_interrupted_lease_write_replays_the_original_commit(self):
        with patch("fleet.store.leases.record_session_base", return_value=False):
            with self.assertRaisesRegex(SessionMismatch, "starting commit"):
                self.start()
        self.assertEqual(self.leases(), [])
        with patch.object(actions, "worktree_head", return_value="2" * 40) as read:
            self.start()
        read.assert_not_called()
        self.assertEqual(len(self.orcas["mac"].workers), 1)
        with open_project(self.project.database) as store:
            [session] = coder_sessions(store, 1)
        self.assertEqual(session["base"], "1" * 40)


class RoundStartBaseTest(RoundCase):
    def test_unprovable_head_leaves_retry_round_unleased(self):
        self.push()
        self.runs(run())
        self.check()
        state = self.ticket()
        self.assertEqual(state.state, "ci_failed")
        seat = actions.Seat("mac", "acct-mac", ROUTE, "normal")
        action = Action("ci_retry", 1, "coder", state.ci_rounds, "normal")
        with patch.object(actions, "worktree_head", return_value=None):
            with self.assertRaisesRegex(OrcaError, "destination HEAD"):
                rounds.start(self.loop, self.project, seat, action, state)
        self.assertEqual((self.orcas["mac"].workers, self.leases()), ([], []))
        self.assertEqual(self.ticket(), state)
        self.assertEqual(rounds.start(self.loop, self.project, seat, action, state), "started")
        self.assertEqual(len(self.orcas["mac"].workers), 1)
