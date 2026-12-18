from dataclasses import asdict, replace
from unittest.mock import patch

from fleet.loop.run.ownership import guarded_close
from fleet.loop.run.terminal_proof import STALE_HANDLE
from fleet.orca import OrcaError
from fleet.store import open_project, seats
from tests.cli.controls_support import ControlsCase
from tests.cli.test_release import ARGS, REQUEUED


class StaleRestartCase(ControlsCase):
    def setUp(self):
        super().setUp()
        self.allow_successor()
        config = self.config / "config.toml"
        config.write_text(config.read_text().replace('orca_route = ["codex", "claude"]', 'orca_route = ["claude"]'))
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        self.session = lease.session
        self.assertTrue(self.session.dispatch.startswith("launch-"))
        self.tracking.cards.clear()
        self.comment = self.enterContext(patch("fleet.cli.release.GitHub", autospec=True)).return_value.comment
        self.listing = {"hostScope": {"hostIds": ["host-a"]}, "terminals": [], "truncated": True}
        self.calls = self.enterContext(patch.object(self.orca, "call", return_value=self.listing))
        code, _, error = self.fleet("restart", "7")
        self.assertNotEqual(code, 0)
        self.assertIn(STALE_HANDLE, error)
        self.assertIn("fleet release", error)
        [self.hold] = self.accounts.reservations(seats.release_targets, self.database, 7)
        self.assertEqual(self.hold[3:7], (self.session.dispatch, STALE_HANDLE, "mac", self.session.terminal))
        with self.assertRaisesRegex(OrcaError, "worker action awaits operator release"):
            guarded_close(self.orca, self.session.terminal, dispatch=self.session.dispatch, accounts=self.accounts)


class ReleaseRecoveryTest(StaleRestartCase):
    def setUp(self):
        super().setUp()
        self.refused()
        with open_project(self.database) as store:
            receipt = store.release_operation(7)
            self.assertEqual(receipt["done"], ["comment"])
            self.assertEqual(receipt["holds"]["uncertain"], [list(self.hold)])

    def refused(self):
        code, _, error = self.fleet(*ARGS)
        self.assertNotEqual(code, 0)
        self.assertIn("--request orchestrator-7", error)
        self.assertEqual([row.session for row in self.leases()], [self.session])
        self.assertEqual(self.tracking.cards, [])
        self.comment.assert_called_once()

    def test_retry_requires_independent_exit_proof_then_replays_once(self):
        self.orca.titles.pop(self.session.terminal)
        self.refused()
        self.listing["truncated"] = False
        for _ in range(2):
            code, _, error = self.fleet(*ARGS)
            self.assertEqual((code, error), (0, ""))
        self.comment.assert_called_once()
        self.assertEqual(self.tracking.cards, REQUEUED)
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.accounts.reservations(seats.release_targets, self.database, 7), [])
        self.assertTrue(self.accounts.reservations(seats.verified_exit, self.session.dispatch, "mac", self.session.terminal))
        self.assertFalse(any(call.args[:2] == ("terminal", "close") for call in self.calls.call_args_list))
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orca.calls))

    def test_live_reused_moved_and_unreachable_workers_stay_held(self):
        self.listing["truncated"] = False
        self.refused()
        self.orca.titles.pop(self.session.terminal)
        for handle, pane in ((self.session.terminal, "different"), ("moved", "pane-1")):
            self.listing["terminals"] = [{"handle": handle, "recordedPaneKey": pane, "executionHostId": "host-a"}]
            self.refused()
        self.calls.side_effect = OrcaError("host unavailable")
        self.refused()
        self.assertEqual(self.accounts.reservations(seats.release_targets, self.database, 7), [self.hold])

    def test_exact_recorded_exit_survives_a_missing_host_but_another_identity_does_not(self):
        self.accounts.reservations(seats.record_exit, self.session.dispatch, 1, host="other",
                                   terminal=self.session.terminal)
        self.refused()
        self.accounts.reservations(seats.record_exit, self.session.dispatch, 2, host="mac",
                                   terminal=self.session.terminal)
        self.calls.side_effect = OrcaError("host unavailable")
        code, _, error = self.fleet(*ARGS)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.tracking.cards, REQUEUED)

    def test_retargeting_during_proof_keeps_the_new_reservation(self):
        self.orca.titles.pop(self.session.terminal)

        def retarget(*args, **kwargs):
            self.accounts.reservations(seats.note_dispatch, self.hold[0], self.session.dispatch, host="mac",
                                       terminal=self.session.terminal, pane="new", worktree="/new", execution_host="host-a")
            return {"hostScope": {"hostIds": ["host-a"]}, "terminals": []}

        self.calls.side_effect = retarget
        self.refused()
        self.assertFalse(self.accounts.reservations(seats.verified_exit, self.session.dispatch, "mac", self.session.terminal))
        self.assertTrue(self.accounts.reservations(seats.uncertain, self.hold[0]))

    def test_replaced_coder_is_never_closed_or_requeued(self):
        successor = replace(self.session, dispatch="launch-new", terminal="new-terminal")
        with open_project(self.database) as store:
            store.replace_session(7, "coder", successor, previously=self.session)
        code, _, error = self.fleet(*ARGS)
        self.assertNotEqual(code, 0)
        self.assertIn("--request orchestrator-7", error)
        self.assertEqual([row.session for row in self.leases()], [successor])
        self.assertEqual(self.tracking.cards, [])
        self.assertEqual(self.accounts.reservations(seats.release_targets, self.database, 7), [self.hold])
        self.comment.assert_called_once()


class ReleaseCaptureTest(StaleRestartCase):
    def test_pre_upgrade_receipt_needs_recorded_exit_after_retarget_before_retry(self):
        targets = [{"role": "coder", "session": asdict(self.session)}]
        with open_project(self.database) as store:
            store.begin_release(7, ARGS[-1], ARGS[3], targets, None, uncertain=[self.hold[:8]])
            store.release_step_done(ARGS[-1], "comment")
        self.accounts.reservations(seats.note_dispatch, self.hold[0], self.session.dispatch, host="mac",
                                   terminal=self.session.terminal, pane="new", worktree="/new", execution_host="host-a")
        self.orca.titles.pop(self.session.terminal)
        self.listing["truncated"] = False
        code, _, error = self.fleet(*ARGS)
        self.assertNotEqual(code, 0)
        self.assertIn("recorded exit", error)
        self.assertIn("--request orchestrator-7", error)
        self.assertFalse(self.accounts.reservations(seats.verified_exit, self.session.dispatch, "mac", self.session.terminal))
        self.assertTrue(self.accounts.reservations(seats.uncertain, self.hold[0]))
        self.assertEqual([row.session for row in self.leases()], [self.session])
        self.assertEqual(self.tracking.cards, [])

        self.accounts.reservations(seats.record_exit, self.session.dispatch, 1, host="mac", terminal=self.session.terminal)
        for _ in range(2):
            code, _, error = self.fleet(*ARGS)
            self.assertEqual((code, error), (0, ""))
        self.comment.assert_not_called()
        self.assertEqual(self.tracking.cards, REQUEUED)
        self.assertEqual(self.leases(), [])
        self.assertFalse(self.accounts.reservations(seats.uncertain, self.hold[0]))

    def assert_unmatched(self, expected):
        code, _, error = self.fleet(*ARGS)
        self.assertNotEqual(code, 0)
        self.assertIn("stale reservation", error)
        self.assertIn("--request orchestrator-7", error)
        self.assertEqual(self.accounts.reservations(seats.release_targets, self.database, 7), [self.hold])
        self.assertEqual([row.session for row in self.leases()], expected)
        self.assertEqual(self.tracking.cards, [])
        self.comment.assert_not_called()
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orca.calls))

    def test_orphan_stale_hold_survives_release_without_a_coder(self):
        with open_project(self.database) as store:
            store.delete_lease(7, "coder", session=self.session)
        self.assert_unmatched([])

    def test_stale_hold_cannot_authorize_release_of_a_different_coder(self):
        successor = replace(self.session, dispatch="launch-other", terminal="other-terminal")
        with open_project(self.database) as store:
            store.replace_session(7, "coder", successor, previously=self.session)
        self.assert_unmatched([successor])
