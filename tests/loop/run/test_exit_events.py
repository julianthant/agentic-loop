from time import time
from unittest.mock import patch

from fleet.loop.run.custody import reconcile, stop_confirmed
from fleet.loop.run.harness import observe
from fleet.store import open_project, seats
from fleet.store.events import RETENTION, ProjectEvents
from tests.store.test_events import logged

from .support import MACHINE
from .test_custody import CAP_ONE, EXITED, LIVE, CustodyCase, StaleHandleOrca


class ExitEventTest(CustodyCase):
    def exits(self):
        return [entry[5] for entry in logged(self.project.database) if entry[2] == "worker_exited"]

    def reconcile(self):
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])

    def closes_and_exits_once(self, issue, dispatch):
        terminal = self.leases()[0].session.terminal
        self.orca.harness[dispatch] = LIVE
        with open_project(self.project.database) as store:
            self.assertTrue(store.delete_lease(issue, "coder", log="ended"))
        self.reconcile()
        self.assertEqual(self.exits(), [])
        self.orca.harness[dispatch] = EXITED | {"worker": {"agentTerminalHandle": terminal}}
        self.reconcile()
        self.reconcile()
        self.assertEqual(self.exits(), [dispatch])

    def test_a_lease_without_a_reservation_logs_its_exit_once_after_it_closes(self):
        self.open_lease(age=60, issue=4)
        [lease] = self.leases()
        self.closes_and_exits_once(4, lease.session.dispatch)

    def test_a_settled_reservation_logs_its_exit_once_after_its_lease_closes(self):
        session = self.launch(5)
        with open_project(self.project.database) as store:
            store.open_lease(5, "coder", repository=self.project.repository, stage="Coding", session=session)
        self.accounts.reservations(lambda connection: connection.execute(
            "UPDATE seat_reservations SET settled_at = 1 WHERE dispatch = ?", (session.dispatch,)))
        self.assertNotIn(session.dispatch, self.accounts.reservations(seats.unresolved))
        self.closes_and_exits_once(5, session.dispatch)

    def test_a_live_lease_confirmed_dead_logs_its_exit_once(self):
        self.open_lease(age=60, issue=6)
        [lease] = self.leases()
        self.orca.harness[lease.session.dispatch] = EXITED | {"worker": {"agentTerminalHandle": lease.session.terminal}}
        self.reconcile()
        self.reconcile()
        self.assertEqual(self.exits(), [lease.session.dispatch])

    def test_held_leases_log_scoped_exits_without_a_dead_projection(self):
        cases = ({}, {"worker": {"state": "stopped"}}, {"terminalResource": {"releaseState": "released"}})
        for issue, response in enumerate(cases, 1):
            self.open_lease(age=60, issue=issue)
            if response:
                self.orca.harness[f"ctx_old_{issue}"] = response | {
                    "worker": {**response.get("worker", {}), "agentTerminalHandle": f"term_old_{issue}"}}
        self.reconcile()
        self.reconcile()
        self.assertCountEqual(self.exits(), ["ctx_old_1", "ctx_old_2", "ctx_old_3"])

    def test_a_launch_pane_under_a_replacement_handle_has_not_exited(self):
        orca = self.orcas["mac"] = StaleHandleOrca()
        session = self.launch(7, orca=orca, machine=CAP_ONE | {"goal_first": ["codex"]})
        with open_project(self.project.database) as store:
            store.open_lease(7, "coder", repository=self.project.repository, stage="Coding", session=session)
        [lease] = self.leases()
        orca.harness[session.dispatch] = EXITED
        observe(orca, self.project, lease, self.accounts, self.clock)
        self.reconcile()
        self.assertEqual(self.exits(), [])

    def test_pruning_the_feed_does_not_repeat_a_held_workers_exit(self):
        self.open_lease(age=60, issue=3)
        [lease] = self.leases()
        self.orca.harness[lease.session.dispatch] = EXITED | {"worker": {"agentTerminalHandle": lease.session.terminal}}
        observe(self.orca, self.project, lease, self.accounts, self.clock)
        self.reconcile()
        self.assertEqual(self.exits(), [lease.session.dispatch])
        ProjectEvents(self.project.database, self.project.repository).prune(time() + RETENTION + 1)
        self.assertEqual(self.exits(), [])
        observe(self.orca, self.project, lease, self.accounts, self.clock)
        self.reconcile()
        self.assertEqual(self.exits(), [])

    def test_an_unconfirmed_retired_worker_can_exit_after_a_week_of_host_outage(self):
        self.open_lease(age=60, issue=8)
        with open_project(self.project.database) as store:
            store.delete_lease(8, "coder")
        with patch("fleet.loop.run.custody.time", return_value=time() + RETENTION + 5):
            reconcile(self.orcas, self.accounts, MACHINE["accounts"], down=("mac",))
            self.assertEqual(self.exits(), [])
            self.reconcile()
            self.reconcile()
        self.assertEqual(self.exits(), ["ctx_old_8"])

    def test_a_broken_project_cannot_prevent_a_healthy_project_exit(self):
        broken = self.project.database.with_name("a-broken.sqlite3")
        broken.write_bytes(b"not a database " * 100)
        self.accounts.reservations(seats.serve, [broken, self.project.database])
        self.open_lease(age=60, issue=9)
        with open_project(self.project.database) as store:
            store.delete_lease(9, "coder")
        self.reconcile()
        self.assertEqual(self.exits(), ["ctx_old_9"])

    def test_an_event_write_failure_keeps_confirmed_seat_settlement_and_retries(self):
        session = self.launch(10)
        with open_project(self.project.database) as store:
            store.open_lease(10, "coder", repository=self.project.repository, stage="Coding", session=session)
            store._connection.execute(
                "CREATE TRIGGER block_exits BEFORE INSERT ON events "
                "WHEN NEW.kind = 'worker_exited' BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        self.assertTrue(stop_confirmed(self.orca, self.accounts, session.dispatch, session.terminal))
        self.assertIn(session.dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(session.dispatch, self.accounts.reservations(seats.unresolved))
        self.reconcile()
        self.assertEqual(self.exits(), [])
        with open_project(self.project.database) as store:
            store._connection.execute("DROP TRIGGER block_exits")
        self.reconcile()
        self.reconcile()
        self.assertEqual(self.exits(), [session.dispatch])

    def test_exit_reconciliation_after_an_accounts_rollback_logs_once(self):
        session = self.launch(7)
        with open_project(self.project.database) as store:
            store.open_lease(7, "coder", repository=self.project.repository, stage="Coding", session=session)

        def interrupted(connection, dispatch, now):
            seats.record_exit(connection, dispatch, now)
            raise RuntimeError("interrupted before the accounts commit")

        with self.assertRaises(RuntimeError):
            self.accounts.reservations(interrupted, session.dispatch, 50)
        self.assertNotIn(session.dispatch, self.accounts.reservations(seats.exits))
        self.assertEqual(self.exits(), [])
        self.accounts.reservations(seats.record_exit, session.dispatch, 60)
        self.reconcile()
        self.reconcile()
        self.assertEqual(self.exits(), [session.dispatch])

    def test_displaced_worker_and_project_watcher_require_the_reported_identity(self):
        session = self.launch(11)
        with open_project(self.project.database) as store:
            store.open_lease(11, "coder", repository=self.project.repository, stage="Coding", session=session)
            store.delete_lease(11, "coder")
        worker = {"state": "stopped", "dispatchId": session.dispatch, "agentTerminalHandle": session.terminal}
        for info in ({"worker": worker | {"agentTerminalHandle": "different"}},
                     {"worker": worker | {"dispatchId": "different"}},
                     {"worker": worker, "dispatch": {"id": "different"}},
                     {"worker": worker | {"agentTerminalHandle": None}}):
            with self.subTest(info=info), patch.object(self.orca, "worker_state", return_value=info):
                self.reconcile()
                self.assertEqual(self.exits(), [])
                self.assertNotIn(session.dispatch, self.accounts.reservations(seats.exits))
        self.orca.harness[session.dispatch] = {"worker": worker}
        self.reconcile()
        self.assertEqual(self.exits(), [session.dispatch])
