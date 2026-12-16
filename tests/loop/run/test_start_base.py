from unittest.mock import patch

from fleet.loop.decide import Action
from fleet.loop.run import actions, rounds
from fleet.loop.run.log import safe_job_message
from fleet.orca import OrcaError
from fleet.store import SessionMismatch, coder_sessions, open_project

from tests.cli import test_handoff
from tests.cli.controls_support import ControlsCase

from . import test_actions
from .support import ROUTE, LoopCase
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
            with self.assertRaisesRegex(OrcaError, "destination HEAD") as refusal:
                rounds.start(self.loop, self.project, seat, action, state)
        self.assertEqual((self.orcas["mac"].workers, self.leases()), ([], []))
        self.assertIn("retry", safe_job_message(str(refusal.exception)))
        self.assertEqual(self.ticket(), state)
        self.assertEqual(rounds.start(self.loop, self.project, seat, action, state), "started")
        self.assertEqual(len(self.orcas["mac"].workers), 1)


class HandoffBaseTest(ControlsCase):
    handoff = test_handoff.HandoffTest.handoff

    def test_unconfirmed_stop_with_a_spare_seat_starts_no_successor(self):
        self.allow_successor()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [old] = self.leases()
        self.orca.fail_next("stop_worker", code="runtime_timeout")
        with patch("fleet.cli.handoff.worktree_head") as read:
            code, _, error = self.handoff(dispatch=old.session.dispatch)
        self.assertEqual(code, 1)
        self.assertIn("not confirmed stopped", error)
        read.assert_not_called()
        self.assertEqual(self.leases()[0].session, old.session)
        self.assertEqual(len(self.orca.workers), 1)

    def test_cross_host_write_failure_replays_only_the_reserved_destination_commit(self):
        self.add_remote_host()
        remote = self.orca_at(environment="Paired PC")
        remote.terminal_replies = [(0, "")]
        remote.workers.append({"state": "stopped", "dispatchId": "ctx_prior", "terminal": "term_prior"})
        self.assertEqual(self.fleet("start", "7", "--host", "pc")[0], 0)
        [old] = self.leases()

        def destination(orca, path):
            self.assertIs(orca, self.orca)
            self.assertEqual(path, self.orca.worktrees["task/a"])
            self.assertEqual(remote.workers[-1]["state"], "stopped")
            self.assertEqual(self.orca.workers, [])
            return "2" * 40

        with patch("fleet.cli.handoff.worktree_head", side_effect=destination) as read:
            with patch("fleet.store.leases.record_session_base", return_value=False):
                code, _, error = self.handoff(dispatch=old.session.dispatch)
            self.assertEqual(code, 1)
            self.assertIn("starting commit", error)
            self.assertEqual(self.leases()[0].session, old.session)
            with open_project(self.database) as store:
                self.assertEqual(len(coder_sessions(store, 7)), 1)
            code, _, error = self.handoff(dispatch=old.session.dispatch)
        self.assertEqual((code, error), (0, ""))
        read.assert_called_once()
        self.assertIn(("terminal_output", {"argv": ["fleet", "lease", "unbind", old.session.terminal,
                                                   old.session.dispatch], "timeout": 15}), remote.calls)
        [worker] = self.orca.workers
        [lease] = self.leases()
        self.assertEqual((lease.session.host, lease.session.dispatch), ("mac", worker["dispatchId"]))
        with open_project(self.database) as store:
            self.assertEqual([s["base"] for s in coder_sessions(store, 7)], ["1" * 40, "2" * 40])
