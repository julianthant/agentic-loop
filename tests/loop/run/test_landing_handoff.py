from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run import landing
from fleet.orca import OrcaError
from fleet.store import open_project, seats

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH


class LandingHandoffTest(LandingCase):
    def handoff(self, dispatch="launch-coder"):
        session = replace(self.leases()[0].session, dispatch=dispatch)
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            store.complete_round(REPO, 1, dispatch=dispatch, terminal=session.terminal,
                                 branch=BRANCH, worktree=str(self.worktree), pushed=self.reviewed)
            if parked := store.parked_coder(1):
                store.forget_parked_coder(parked)
            self.assertTrue(store.enter_landing(store.ticket_round(REPO, 1), "push"))
        self.state = self.ticket()
        self.orca = self.orcas[session.host]
        self.identity = dispatch, session.host, session.terminal
        self.assertFalse(self.accounts.reservations(seats.verified_exit, *self.identity))

    def advance(self, code):
        gone = OrcaError("terminal unavailable", code)
        with (patch.object(self.orca, "stop_worker", side_effect=gone),
              patch.object(self.orca, "show_terminal", side_effect=gone)):
            landing.advance_landing(self.loop, self.project, self.state)

    def test_stale_launch_without_pane_evidence_advances(self):
        self.handoff()
        self.orca.worker_state.side_effect = None
        self.orca.worker_state.return_value = {"terminal": {"connected": False}}
        self.advance("terminal_handle_stale")
        self.assertTrue(self.accounts.reservations(seats.verified_exit, *self.identity))
        self.assertEqual(self.ticket().state, "landing")

    def test_missing_terminal_and_inactive_dispatch_advance(self):
        self.handoff("ctx_coder")
        self.orca.worker_state.side_effect = OrcaError("inactive", "dispatch_inactive")
        self.advance("terminal_not_found")
        self.assertTrue(self.accounts.reservations(seats.verified_exit, *self.identity))
        self.assertEqual(self.ticket().state, "landing")

    def test_unproven_exit_keeps_the_round_waiting(self):
        self.handoff("ctx_coder")
        active = {"worker": {"state": "ready", "agentTerminalHandle": self.state.terminal}}
        for down, code, status in (
            (True, "terminal_not_found", OrcaError("inactive", "dispatch_inactive")),
            (False, "runtime_timeout", OrcaError("inactive", "dispatch_inactive")),
            (False, "terminal_handle_stale", OrcaError("timeout", "runtime_timeout")),
            (False, "terminal_not_found", active),
            (False, "terminal_handle_stale", active | {"terminal": {"connected": False}}),
        ):
            with self.subTest(down=down, code=code, status=status):
                self.orca.worker_state.side_effect = status if isinstance(status, Exception) else None
                self.orca.worker_state.return_value = status
                with patch.object(self.loop, "_down", return_value={self.state.host} if down else set()):
                    with self.assertRaises(landing.LandingWait):
                        self.advance(code)
                self.assertFalse(self.accounts.reservations(seats.verified_exit, *self.identity))
                self.assertEqual(self.ticket(), self.state)
