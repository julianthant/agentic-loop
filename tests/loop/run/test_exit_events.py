from fleet.loop.run.custody import reconcile
from fleet.loop.run.harness import observe
from fleet.store import open_project, seats
from tests.store.test_events import logged

from .support import MACHINE
from .test_custody import EXITED, LIVE, CustodyCase


class ExitEventTest(CustodyCase):
    def exits(self):
        return [entry[5] for entry in logged(self.project.database) if entry[2] == "worker_exited"]

    def reconcile(self):
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])

    def closes_and_exits_once(self, issue, dispatch):
        self.orca.harness[dispatch] = LIVE
        with open_project(self.project.database) as store:
            self.assertTrue(store.delete_lease(issue, "coder", log="ended"))
        self.reconcile()
        self.assertEqual(self.exits(), [])
        self.orca.harness[dispatch] = EXITED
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

    def test_a_live_lease_observed_dead_logs_its_exit_once(self):
        self.open_lease(age=60, issue=6)
        [lease] = self.leases()
        self.orca.harness[lease.session.dispatch] = EXITED
        observe(self.orca, self.project, lease, self.accounts, self.clock)
        observe(self.orca, self.project, lease, self.accounts, self.clock)
        self.assertEqual(self.exits(), [lease.session.dispatch])

    def test_an_exit_retried_after_an_accounts_rollback_logs_once(self):
        session = self.launch(7)
        def interrupted(connection, dispatch, now):
            seats.record_exit(connection, dispatch, now)
            raise RuntimeError("interrupted before the accounts commit")

        with self.assertRaises(RuntimeError):
            self.accounts.reservations(interrupted, session.dispatch, 50)
        self.assertNotIn(session.dispatch, self.accounts.reservations(seats.exits))
        self.accounts.reservations(seats.record_exit, session.dispatch, 60)
        self.assertEqual(self.exits(), [session.dispatch])
