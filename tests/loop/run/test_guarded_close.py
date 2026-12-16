from dataclasses import replace
from unittest.mock import patch

from fleet.loop.decide import Action
from fleet.loop.run.actions import Seat
from fleet.loop.run.custody import reconcile
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.release import release
from fleet.loop.run.restart import restart
from fleet.orca import Orca, OrcaError
from fleet.orca.failure import CODEX_DISCOVERY_TIMEOUT
from fleet.orca.worker_environment import publish_environment
from fleet.store import open_project, seats

from .launch_case import LaunchCase
from .support import MACHINE, REPO, ROUTE


class GuardedCloseTest(LaunchCase):
    hosts = ("mac", "pc")

    def competing_failure(self, state):
        adapter = Orca()
        receipt = {"state": state, "dispatchId": "ctx_failed", "turnStart": "unobserved",
                   "effects": [{"kind": "terminal", "action": "created", "role": "agent", "id": "pane-failed"}]}
        other = self.dir / "second.db"
        with open_project(other):
            self.accounts.reservations(seats.serve, [self.db, other])

        def call(*args, **kwargs):
            if args[:2] == ("terminal", "read"):
                return {"terminal": {"tail": [CODEX_DISCOVERY_TIMEOUT]}}
            self.assertEqual(args[:2], ("orchestration", "worker-start"))
            with open_project(other) as store:
                store.open_lease(2, "coder", repository=REPO, stage="Coding",
                                 session=replace(self.owner.session, dispatch="ctx_other", terminal="pane-failed"))
            error = OrcaError("launch failed")
            error.receipt, error.refused = receipt, state == "failed"
            raise error

        def start(lock, agent, account, reselect, reserve, launch):
            return launch(reserve())

        with (patch.object(self.orca, "start_worker", adapter.start_worker),
              patch("fleet.orca.adapter.require_codex_wrapper"),
              patch.object(adapter, "_start_on_account", start),
              patch.object(adapter, "call", side_effect=call) as calls):
            with self.assertRaises(OrcaError):
                self.launch()
            self.assertEqual(sum(c.args[:2] == ("orchestration", "worker-start") for c in calls.call_args_list), 1)
        self.assertIn("launch", self.reported()["reason"])

    def test_supervised_starting_dispatch_is_held_when_its_terminal_is_claimed(self):
        self.competing_failure("starting")

    def test_created_terminal_on_refusal_is_held_when_claimed(self):
        self.competing_failure("failed")

    def test_discovery_timeout_is_held_without_a_stop_or_retry_when_claimed(self):
        self.competing_failure("outcome_unknown")

    def test_interruption_immediately_after_cross_host_transfer_preserves_cleanup(self):
        old = self.owner.session
        publish_environment(self.orca, self.accounts, old, self.values)
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])

        def interrupt(session):
            self.assertEqual(self.leases()[0].session, session)
            raise RuntimeError("interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            restart(self.orcas["pc"], self.orca, self.accounts, self.project, info,
                    Seat("pc", "acct-pc", ROUTE, "normal"), Action("restart", 1, "coder", 1, "normal"),
                    self.owner, tracking=self.tracking, run="run_fleet", machine=MACHINE,
                    tracking_url=self.tracking.url, committed=interrupt)
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual([fields["dispatch"] for name, fields in self.orca.calls if name == "stop_worker"], [old.dispatch])
        self.assertIsNone(self.accounts.read_worker_environment(old.terminal))

    def test_release_rechecks_the_terminal_against_other_served_projects(self):
        other = self.dir / "second.db"
        with open_project(other) as store:
            store.open_lease(2, "coder", repository=REPO, stage="Coding",
                             session=replace(self.owner.session, dispatch="ctx_other"))
        self.accounts.reservations(seats.serve, [self.db, other])
        with self.assertRaisesRegex(OrcaError, "competing claim"):
            release(self.orca, self.project, self.owner, check_store=self.accounts)
        self.assertEqual(self.leases()[0].session, self.owner.session)
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orca.calls))
        self.assertIn("competing claim", self.reported()["reason"])

    def test_cleared_supervised_request_can_resume_after_reconciliation_with_its_incumbent(self):
        start = self.orca.start_worker

        def lost(**fields):
            start(**fields)
            raise OrcaError("lost response")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OrcaError, "lost response"):
            self.launch()
        with open_project(self.db) as store:
            store.cancel_replacement("replace")
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        session = self.launch()
        self.assertEqual(session.dispatch, self.orca.starts["replace"]["dispatch"])
        self.assertEqual(len(self.orca.workers), 1)

    def test_cleared_request_with_a_different_incumbent_still_reports_missing_receipt(self):
        def lost(**fields):
            fields["before_start"]()
            raise OrcaError("lost response")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OrcaError, "lost response"):
            self.launch()
        self.revoke(self.owner.session, reclaim=True)
        self.assertIn("dispatch", self.reported()["reason"])

    def test_release_refuses_a_dispatch_now_pointing_at_another_projects_terminal(self):
        other = self.dir / "live.db"
        with open_project(other) as store:
            store.open_lease(2, "coder", repository=REPO, stage="Coding",
                             session=replace(self.owner.session, dispatch="ctx_other", terminal="moved"))
        self.accounts.reservations(seats.serve, [self.db, other])
        adapter = Orca()
        with patch.object(adapter, "call", return_value={"worker": {"agentTerminalHandle": "moved"}}) as call:
            with self.assertRaisesRegex(OrcaError, "handle"):
                release(adapter, self.project, self.owner, check_store=self.accounts)
        self.assertEqual([c.args[:2] for c in call.call_args_list], [("orchestration", "worker-show")])
        self.assertIn("handle", self.reported()["reason"])

    def test_a_lost_release_close_is_visible_and_never_stops_a_whole_dispatch(self):
        adapter = Orca()
        projection = {"terminalResource": {"terminalHandle": self.owner.session.terminal}}
        with patch.object(adapter, "call", side_effect=[projection, OrcaError("reply lost", "runtime_timeout")]) as call:
            with self.assertRaisesRegex(OrcaError, "reply lost"):
                release(adapter, self.project, self.owner, check_store=self.accounts)
        self.assertEqual(call.call_args.args, ("terminal", "close", "--terminal", self.owner.session.terminal))
        self.assertEqual(self.leases()[0].session, self.owner.session)
        self.assertIn("unconfirmed", self.reported()["reason"])

    def test_an_empty_registry_cannot_authorize_a_worker_close(self):
        from fleet.loop.run.ownership import guarded_close

        self.accounts.reservations(seats.serve, [])
        with self.assertRaises(OrcaError):
            guarded_close(self.orca, "pane", dispatch="ctx_paired", accounts=self.accounts)
        self.assertFalse(any(name == "close_terminal" for name, _ in self.orca.calls))

    def test_failed_start_and_discovery_never_close_a_retargeted_or_unproven_dispatch(self):
        from fleet.loop.run.ownership import guarded_close

        for action in ("dispatch", "discovery"):
            for projection in ({}, {"worker": {"agentTerminalHandle": "moved"}}, {"worker": ["bad"]},
                               {"dispatchId": "other", "worker": {"agentTerminalHandle": "recorded"}},
                               {"worker": {"agentTerminalHandle": "recorded"},
                                "terminalResource": {"terminalHandle": ["bad"]}}):
                adapter = Orca()
                with self.subTest(action=action, projection=projection), patch.object(
                        adapter, "call", return_value=projection) as call, self.assertRaisesRegex(OrcaError, "handle"):
                    guarded_close(adapter, "recorded", dispatch="failed", action=action, accounts=self.accounts)
                self.assertEqual([c.args[:2] for c in call.call_args_list], [("orchestration", "worker-show")])

    def test_recorded_owner_and_replacement_retry_cannot_override_a_close_hold(self):
        from fleet.loop.run.ownership import guarded_close

        session = self.launch()
        target = self.accounts.reservations(seats.action_target, session.dispatch, session.terminal)
        self.accounts.reservations(seats.hold_action, target["request"], "worker close unconfirmed")
        with patch.object(self.orca, "stop_worker") as stop:
            for owner in ("recorded", None, (self.db, 1, "coder")):
                with self.assertRaisesRegex(OrcaError, "release"):
                    guarded_close(self.orca, session.terminal, dispatch=session.dispatch, accounts=self.accounts,
                                  action="stop", owner=owner)
            stop.assert_not_called()

    def test_timeout_on_an_ordinary_reserved_worker_does_not_permit_a_second_stop(self):
        from fleet.loop.run import actions
        from fleet.loop.run.custody import stop_reserved_worker

        request = "misrouted"
        session = actions.launch_worker(
            self.orca, self.accounts, MACHINE, self.seat, run="run_fleet", worktree="/w", brief="b",
            title="coder", request=request, occupant=(str(self.db), 2, "coder"))
        self.orca.fail_next("stop_worker", code="runtime_timeout")
        for _ in range(2):
            self.assertFalse(stop_reserved_worker(self.orca, self.accounts, request, session.dispatch, session.terminal))
        self.assertEqual(sum(name == "stop_worker" for name, _ in self.orca.calls), 1)

    def test_competing_close_cannot_replace_a_lost_reply_with_a_transient_scan_hold(self):
        from fleet.loop.run.ownership import guarded_close

        session = self.launch()
        close = self.orca.close_terminal
        before = self.accounts.reservations(seats.action_target, session.dispatch, session.terminal)

        def attempt():
            guarded_close(self.orca, session.terminal, dispatch=session.dispatch, accounts=self.accounts)

        def lost(terminal):
            close(terminal)
            with self.assertRaises(OrcaError):
                attempt()
            raise OrcaError("reply lost")

        with patch.object(self.orca, "close_terminal", side_effect=lost) as sent:
            with self.assertRaisesRegex(OrcaError, "reply lost"):
                attempt()
            self.accounts.reservations(seats.blocked_scan, False)
            self.assertIn("unconfirmed", self.reported()["reason"])
            held = self.accounts.reservations(seats.action_target, session.dispatch, session.terminal)
            with (patch.object(seats, "action_target", side_effect=[before, held]),
                  self.assertRaisesRegex(OrcaError, "operator release")):
                attempt()
            sent.assert_called_once_with(session.terminal)

    def test_release_snapshot_cannot_acknowledge_a_retargeted_reservation(self):
        lease = self.owner
        key = self.accounts.reservations(seats.predecessor, self.db, lease, "held", self.clock.now)
        self.accounts.reservations(seats.flag_replacement, key, "worker close unconfirmed")
        snapshot = self.accounts.reservations(seats.release_targets, self.db, lease.issue)
        self.assertTrue(self.accounts.reservations(seats.captured_close, snapshot, self.db, lease))
        self.accounts.reservations(seats.note_dispatch, key, lease.session.dispatch, host="pc", terminal="new")
        self.assertFalse(self.accounts.reservations(seats.captured_close, snapshot, self.db, lease))
        self.accounts.reservations(seats.clear_uncertain, snapshot, self.clock.now)
        self.assertTrue(self.accounts.reservations(seats.uncertain, key))

    def test_project_only_closes_do_not_create_a_missing_accounts_store(self):
        from fleet.loop.run.ownership import guarded_close
        from fleet.store.accounts import AccountsStore

        accounts = AccountsStore(self.dir / "missing" / "accounts.sqlite3")
        session = self.owner.session
        owner = self.db, self.owner.issue, self.owner.role
        with (patch.object(self.orca, "close_terminal") as close, patch.object(self.orca, "stop_worker") as stop):
            guarded_close(self.orca, "unleased", dispatch="other", database=self.db, accounts=accounts)
            guarded_close(self.orca, session.terminal, dispatch=session.dispatch, owner=owner, action="stop",
                          accounts=accounts)
            with self.assertRaisesRegex(OrcaError, "competing claim"):
                guarded_close(self.orca, session.terminal, dispatch=session.dispatch, database=self.db, accounts=accounts)
            close.assert_called_once_with("unleased")
            stop.assert_called_once_with(session.dispatch, terminal=session.terminal)
        self.assertFalse(accounts.path.exists())

    def test_local_stop_failure_releases_intent_for_a_retry(self):
        from fleet.loop.run.ownership import guarded_close

        session = self.owner.session
        owner = self.db, self.owner.issue, self.owner.role
        self.accounts.reservations(seats.predecessor, self.db, self.owner, "startup", self.clock.now)

        def attempt():
            guarded_close(self.orca, session.terminal, dispatch=session.dispatch, owner=owner, action="stop",
                          accounts=self.accounts)

        with patch.object(self.orca, "stop_worker", side_effect=[RuntimeError("stop failed"), {}]) as stop:
            with self.assertRaisesRegex(RuntimeError, "stop failed"):
                attempt()
            target = self.accounts.reservations(seats.action_target, session.dispatch, session.terminal)
            self.assertIsNone(target["uncertain"])
            attempt()
            self.assertEqual(stop.call_count, 2)

    def test_a_refused_confirmation_closes_nothing_and_releases_intent_for_a_retry(self):
        from fleet.loop.run.ownership import guarded_close

        session = self.launch()

        def refuse():
            target = self.accounts.reservations(seats.action_target, session.dispatch, session.terminal)
            self.assertIsNotNone(target["uncertain"])
            error = OrcaError("ownership changed")
            error.refused = True
            raise error

        def attempt(confirm):
            guarded_close(self.orca, session.terminal, dispatch=session.dispatch, accounts=self.accounts, confirm=confirm)

        with patch.object(self.orca, "close_terminal") as close:
            with self.assertRaisesRegex(OrcaError, "ownership changed"):
                attempt(refuse)
            close.assert_not_called()
            target = self.accounts.reservations(seats.action_target, session.dispatch, session.terminal)
            self.assertIsNone(target["uncertain"])
            attempt(lambda: None)
            close.assert_called_once_with(session.terminal)

    def test_transport_timeout_keeps_the_stop_intent(self):
        from fleet.loop.run.ownership import guarded_close

        session = self.owner.session
        owner = self.db, self.owner.issue, self.owner.role
        with patch.object(self.orca, "stop_worker", side_effect=TimeoutError("lost reply")) as stop:
            for _ in range(2):
                with self.assertRaises(OrcaError):
                    guarded_close(self.orca, session.terminal, dispatch=session.dispatch, owner=owner, action="stop",
                                  accounts=self.accounts)
            stop.assert_called_once_with(session.dispatch, terminal=session.terminal)
