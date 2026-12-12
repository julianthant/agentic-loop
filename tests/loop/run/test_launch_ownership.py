import json
import os
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

from fleet.cli import main
from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.custody import reconcile
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart
from fleet.orca.adapter import retry_id
from fleet.orca.worker_environment import lease_environment, publish_environment, write_environment
from fleet.store import ProjectStore, StoreError, custody, open_project, seats
from fleet.store.accounts import AccountsStore
from fleet.store.database import connect

from .support import MACHINE, REPO, ROUTE, LoopCase, row
from .test_custody import EXITED, LIVE


class LaunchOwnershipTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=10)
        [self.owner] = self.leases()
        self.orca = self.orcas["mac"]
        self.db = self.project.database
        self.seat = actions.Seat("mac", "acct-mac", ROUTE, "normal")
        self.values = lease_environment(REPO, 1, "coder", self.db)

    def revoke(self, session, *, reclaim=False):
        with open_project(self.db) as other:
            self.assertTrue(other.delete_lease(1, "coder", session=session))
            if reclaim:
                other.open_lease(1, "coder", repository=REPO, stage="Coding",
                                 session=replace(session, dispatch="ctx_new", terminal="term_new"))

    def launch(self, machine=MACHINE):
        with open_project(self.db) as store:
            store.freeze_brief(self.owner, "replace")
        return actions.launch_worker(
            self.orca, self.accounts, machine, self.seat, run="run_fleet", worktree="/w", brief="frozen",
            title="coder", request="replace", occupant=(str(self.db), 1, "coder"), environment=self.values,
            frozen_dispatch=self.owner.session.dispatch, restart=True)

    def assert_cleaned(self, session):
        self.assertEqual(self.accounts.read_worker_environment(session.terminal)["values"]["FLEET_DISPATCH_ID"],
                         session.dispatch)
        self.orca.harness[session.dispatch] = LIVE
        stop = self.orca.stop_worker

        def confirm(dispatch, **kwargs):
            stop(dispatch, **kwargs)
            self.orca.harness[dispatch] = EXITED

        with patch.object(self.orca, "stop_worker", confirm):
            self.check()
            self.check()
        self.assertEqual(self.orca.workers[0]["state"], "stopped")
        self.assertIsNone(self.accounts.read_worker_environment(session.terminal))
        self.assertEqual([fields["dispatch"] for name, fields in self.orca.calls
                          if name == "stop_worker" and fields["dispatch"] == session.dispatch], [session.dispatch])

    def test_deleted_at_reservation_even_if_an_older_launcher_continues(self):
        admit = self.accounts.admit

        def reserve(*args, **kwargs):
            result = admit(*args, **kwargs)
            self.revoke(self.owner.session)
            return result

        with patch.object(self.accounts, "admit", reserve), patch.object(actions, "verify_replacement"):
            session = self.launch()
        self.assert_cleaned(session)

    def test_reclaimed_during_submission_by_a_connection_without_the_submission_guard(self):
        start = self.orca.start_worker

        def submit(**kwargs):
            kwargs.pop("before_start")()
            with patch("fleet.store.guard_submissions"):
                self.revoke(self.owner.session, reclaim=True)
            return start(**kwargs)

        with patch.object(self.orca, "start_worker", submit):
            session = self.launch()
        self.assert_cleaned(session)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_new")

    def test_deleted_between_receipt_and_publication(self):
        def publish(*args, **kwargs):
            self.revoke(self.owner.session)
            publish_environment(*args, **kwargs)

        with patch.object(actions, "publish_environment", publish):
            session = self.launch()
        self.assert_cleaned(session)

    def test_transferred_worker_is_still_found_after_seat_settlement(self):
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])

        def committed(session):
            self.accounts.reservations(seats.settle, actions.worker_start_key(next(iter(self.orca.starts))), 1)
            self.revoke(session, reclaim=True)

        session = restart(self.orca, self.orca, self.accounts, self.project, info, self.seat,
                          Action("restart", 1, "coder", 1, "normal"), self.owner, tracking=self.tracking,
                          run="run_fleet", machine=MACHINE, committed=committed)
        self.assertNotIn(session.dispatch, self.accounts.reservations(seats.unresolved))
        self.assert_cleaned(session)

    def test_custody_then_lease_protect_the_worker_and_its_environment(self):
        session = self.launch()
        self.orca.harness[session.dispatch] = LIVE
        for leased in (False, True):
            if leased:
                with open_project(self.db) as store:
                    self.assertTrue(store.restart_session(self.owner, session, request="replace"))
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
            self.assertEqual(self.orca.workers[0]["state"], "ready")
            self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))

    def test_parked_successor_retains_its_terminal_and_environment(self):
        session = self.launch()
        self.orca.harness[session.dispatch] = LIVE
        with open_project(self.db) as store:
            self.assertTrue(store.restart_session(self.owner, session, request="replace"))
            store.complete_round(REPO, 1, dispatch=session.dispatch, terminal=session.terminal,
                                 branch="task/1", worktree="/w", pushed="1" * 40)
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))

    def test_failed_stop_retries_without_deleting_a_new_binding(self):
        session = self.launch()
        self.revoke(self.owner.session)
        self.orca.harness[session.dispatch] = LIVE
        self.orca.fail_next("stop_worker", code="runtime_timeout")
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertIsNone(self.accounts.read_worker_environment(session.terminal))
        self.assertNotIn(session.dispatch, self.accounts.reservations(seats.exits))
        publish_environment(self.orca, self.accounts, replace(session, dispatch="ctx_other"), self.values)
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.orca.workers[0]["state"], "stopped")
        self.assertEqual(self.accounts.read_worker_environment(session.terminal)["values"]["FLEET_DISPATCH_ID"],
                         "ctx_other")

    def test_paired_withdrawal_retries_after_exit_and_compares_the_dispatch_on_the_host(self):
        remote = AccountsStore(self.dir / "remote.sqlite3")
        self.values = lease_environment(REPO, 1, "coder", self.db, remote_worktree="/w")
        with patch.object(self.orca, "bind_worker_environment") as bind:
            session = self.launch()
        terminal, values = bind.call_args.args
        self.revoke(self.owner.session)
        self.orca.harness[session.dispatch] = EXITED
        configured = MACHINE["accounts"] | {"local_host": "elsewhere"}
        self.orca.terminal_replies.append((1, "unavailable"))
        reconcile(self.orcas, self.accounts, configured)
        self.assertIn(session.dispatch, self.accounts.reservations(seats.exits))

        def run(argv, timeout):
            self.assertEqual(argv, ["fleet", "lease", "unbind", terminal, session.dispatch])
            return main(argv[1:]), ""

        with (patch.dict(os.environ, {}, clear=True), patch("fleet.cli.lease.local_store", return_value=remote),
              patch.object(self.orca, "terminal_output", side_effect=run) as command):
            write_environment(remote, terminal, values)
            reconcile(self.orcas, self.accounts, configured)
            self.assertIsNone(remote.read_worker_environment(terminal))
            write_environment(remote, terminal, values | {"FLEET_DISPATCH_ID": "ctx_other"})
            self.assertEqual(main(["lease", "unbind", terminal, session.dispatch]), 0)
            self.assertIsNotNone(remote.read_worker_environment(terminal))
            reconcile(self.orcas, self.accounts, configured)
            command.assert_called_once()

    def test_claim_during_orca_observation_prevents_stop_and_withdrawal(self):
        session = self.launch()
        self.revoke(self.owner.session)

        def observe(dispatch, **kwargs):
            if dispatch != session.dispatch or self.leases():
                return LIVE
            with open_project(self.db) as store:
                store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            return LIVE

        with patch.object(self.orca, "worker_state", observe):
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.leases()[0].session, session)
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))

    def test_lost_agent_launch_reply_uses_only_the_admitted_operation_receipt(self):
        start = self.orca.start_worker

        def lost(**kwargs):
            start(**kwargs)
            raise OSError("reply lost")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OSError, "reply lost"):
            self.launch(MACHINE | {"goal_first": ["codex"]})
        self.revoke(self.owner.session, reclaim=True)
        [worker] = self.orca.workers
        [operation] = [fields["operation"] for name, fields in self.orca.calls if name == "start_worker"]
        launch = {"worktreeId": "repo::/w", "prompt": {"outcome": "handed-to-terminal"},
                  "outcome": {"kind": "terminal", "handle": worker["terminal"], "paneKey": "pane_goal"}}
        row = json.dumps({"operationId": operation, "outcome": {"status": "succeeded", "launch": launch}})
        with (patch.dict(os.environ, {"ORCA_USER_DATA_PATH": str(self.dir)}),
              closing(connect(self.dir / "agent-session-domain.db")) as ledger,
              patch.object(self.orca, "call", return_value={}) as call):
            ledger.execute("CREATE TABLE agent_session_operations (operation_id TEXT, row_json TEXT)")
            ledger.execute("INSERT INTO agent_session_operations VALUES ('another', ?)", (row,))
            ledger.commit()
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
            self.assertEqual(worker["state"], "ready")
            ledger.execute("UPDATE agent_session_operations SET operation_id = ?", (operation,))
            ledger.commit()
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
            self.assertEqual(worker["state"], "stopped")
            self.assertIn(worker["dispatchId"], self.accounts.reservations(seats.exits))
            self.assertFalse(any(args[:2] == ("agent", "launch") for args, _ in call.call_args_list))
        self.assertEqual([name for name, _ in self.orca.calls if name == "start_worker"], ["start_worker"])

    def test_lost_reply_waits_for_a_completed_receipt_without_relaunching(self):
        start = self.orca.start_worker

        def lost(**kwargs):
            start(**kwargs)
            raise OSError("reply lost")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OSError, "reply lost"):
            self.launch()
        self.revoke(self.owner.session, reclaim=True)
        [worker] = self.orca.workers
        key = None, retry_id("replace")
        self.orca.request_receipts[key] = {"state": "pending"}
        self.check()
        self.assertEqual(worker["state"], "ready")
        self.orca.request_receipts[key] = {
            "state": "completed", "method": "orchestration.workerStart",
            "receipt": {"dispatchId": worker["dispatchId"], "effects": [
                {"kind": "terminal", "role": "agent", "id": worker["terminal"]}]}}
        self.check()
        self.assertEqual(worker["state"], "stopped")
        self.assertEqual([name for name, _ in self.orca.calls if name == "start_worker"], ["start_worker"])
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_new")

    def test_restart_transfer_loses_to_a_claim_for_the_exact_successor(self):
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        transfer = ProjectStore.restart_session

        def reclaim(store, lease, session, **kwargs):
            self.revoke(lease.session)
            with open_project(self.db) as other:
                other.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            publish_environment(self.orca, self.accounts, session, self.values)
            return transfer(store, lease, session, **kwargs)

        with (patch.object(ProjectStore, "restart_session", reclaim),
              self.assertRaisesRegex(RuntimeError, "lease changed before the restart")):
            restart(self.orca, self.orca, self.accounts, self.project, info, self.seat,
                    Action("restart", 1, "coder", 1, "normal"), self.owner, tracking=self.tracking,
                    run="run_fleet", machine=MACHINE)
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        [successor] = self.leases()
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(successor.session.terminal))

    def test_restart_transfer_loses_lease_and_initial_stop_is_unconfirmed(self):
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        transfer = ProjectStore.restart_session
        receipts, attempts = [], []
        second = self.dir / "second.sqlite3"
        with open_project(second):
            self.accounts.reservations(seats.serve, [self.db, second])
        stop = self.orca.stop_worker

        def intercept(dispatch, **kwargs):
            if receipts and dispatch == receipts[0].dispatch:
                with self.assertRaisesRegex(StoreError, "cleanup in progress"), open_project(second) as other:
                    other.open_lease(2, "coder", repository=REPO, stage="Coding", session=receipts[0])
                attempts.append(dispatch)
            return stop(dispatch, **kwargs)

        def reclaim(store, lease, session, **kwargs):
            self.revoke(lease.session, reclaim=True)
            receipts.append(session)
            publish_environment(self.orca, self.accounts, session, self.values)
            self.orca.fail_next("stop_worker", code="runtime_timeout")
            return transfer(store, lease, session, **kwargs)

        with (patch.object(ProjectStore, "restart_session", reclaim), patch.object(self.orca, "stop_worker", intercept),
              self.assertRaisesRegex(RuntimeError, "lease changed before the restart")):
            restart(self.orca, self.orca, self.accounts, self.project, info, self.seat,
                    Action("restart", 1, "coder", 1, "normal"), self.owner, tracking=self.tracking,
                    run="run_fleet", machine=MACHINE)
        [session] = receipts
        self.assertEqual(attempts, [session.dispatch])
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))
        self.check()
        self.assertEqual(self.orca.workers[0]["state"], "stopped")
        self.assertIsNone(self.accounts.read_worker_environment(session.terminal))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_new")

    def test_active_resource_protects_displaced_worker_until_release(self):
        session = self.launch()
        with open_project(self.db) as store:
            self.assertTrue(store.restart_session(self.owner, session, request="replace"))
            custody.take(store, "device", 1, dispatch=session.dispatch, terminal=session.terminal)
            [current] = store.list_leases()
            self.assertTrue(store.restart_session(current, replace(session, dispatch="ctx_new", terminal="term_new")))
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))
        with open_project(self.db) as store:
            custody.force_release(store, "device", 1)
        self.assert_cleaned(session)

    def test_second_project_claim_during_observation_protects_a_reused_terminal(self):
        session = self.launch()
        self.revoke(self.owner.session)
        second = self.dir / "second.sqlite3"
        with open_project(second) as other:
            self.accounts.reservations(seats.serve, [self.db, second])

            def observe(dispatch, **kwargs):
                if dispatch == session.dispatch and not other.list_leases():
                    other.open_lease(2, "coder", repository=REPO, stage="Coding",
                                     session=replace(session, dispatch="ctx_reused"))
                return LIVE

            with patch.object(self.orca, "worker_state", observe):
                reconcile(self.orcas, self.accounts, MACHINE["accounts"])
            self.assertEqual(other.list_leases()[0].session.terminal, session.terminal)
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))

    def test_unreadable_served_project_defers_cleanup(self):
        session = self.launch()
        self.revoke(self.owner.session)
        self.orca.harness[session.dispatch] = LIVE
        broken = self.dir / "broken.sqlite3"
        broken.write_bytes(b"not a database " * 100)
        self.accounts.reservations(seats.serve, [self.db, broken])
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.orca.workers[0]["state"], "ready")
        self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))
        self.accounts.reservations(seats.serve, [self.db])
        self.assert_cleaned(session)

    def test_cleanup_excludes_claims_during_stop_and_already_exited_withdrawal(self):
        session = self.launch()
        self.revoke(self.owner.session)
        stop = self.orca.stop_worker
        withdraw = seats.withdraw_environment
        attempts = []
        second = self.dir / "second.sqlite3"
        with open_project(second):
            self.accounts.reservations(seats.serve, [self.db, second])

        def claim(stage):
            with self.assertRaisesRegex(StoreError, "cleanup in progress"), open_project(self.db) as other:
                other.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            for alias in (replace(session, terminal="term_other"), replace(session, dispatch="ctx_other")):
                with self.assertRaisesRegex(StoreError, "cleanup in progress"), open_project(second) as other:
                    other.open_lease(2, "coder", repository=REPO, stage="Coding", session=alias)
            attempts.append(stage)

        def stopping(*args, **kwargs):
            claim("stop")
            return stop(*args, **kwargs)

        def withdrawing(*args):
            claim("withdraw")
            if len(attempts) == 2:
                raise OSError("interrupted withdrawal")
            withdraw(*args)

        with patch.object(self.orca, "stop_worker", stopping), patch.object(seats, "withdraw_environment", withdrawing):
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
            self.assertIsNotNone(self.accounts.read_worker_environment(session.terminal))
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(attempts, ["stop", "withdraw", "withdraw"])
        self.assertIsNone(self.accounts.read_worker_environment(session.terminal))
        with open_project(self.db) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
