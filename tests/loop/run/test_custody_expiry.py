from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fleet.loop.run.custody_wake import nudge, wake
from fleet.store import DecisionsStore, custody, custody_expiry, events, open_project
from fleet.store.accounts import AccountsStoreError
from tests.loop.run.support import LoopCase, row


class CustodyExpiryTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(issue, "In Progress") for issue in (1, 2, 3)]
        for issue in (1, 2, 3):
            self.open_lease(issue=issue, age=0)
        self.sessions = {lease.issue: lease.session for lease in self.leases()}
        for issue in self.sessions:
            self.custody(custody.take, issue)
        self.decisions = DecisionsStore(self.accounts.path)
        self.limit(5)

    def limit(self, minutes):
        example = Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml"
        (self.dir / "fleet.toml").write_text(
            example.read_text() + f'\n[custody.window]\nhost = "laptop"\nmax_minutes = {minutes}\n')

    def custody(self, action, issue):
        session = self.sessions[issue]
        with open_project(self.project.database, clock=self.clock) as store:
            return action(store, "window", issue, dispatch=session.dispatch, terminal=session.terminal)

    def flags(self):
        return [flag for flag in self.check()["decisions"] if flag["condition"] == "custody:window"]

    def listed(self):
        return [item for item in self.decisions.list_decisions() if "window" in item.subject]

    def holder(self):
        with open_project(self.project.database) as store:
            return custody.listing(store, "window")["holder"]

    def take_as_operator(self):
        for issue in self.sessions:
            self.custody(custody.release, issue)
        with open_project(self.project.database, clock=self.clock) as store:
            self.assertTrue(custody.operator_take(store, "window", "measure")["granted"])

    def test_operator_at_budget_gets_one_decision_and_keeps_custody(self):
        self.take_as_operator()
        self.clock.now += 299
        self.assertEqual(self.flags(), [])
        self.clock.now += 1
        (flag,) = self.flags()
        self.assertEqual(self.flags(), [flag])
        (decision,) = self.listed()
        self.assertIn("Operator has held window", decision.subject)
        self.assertNotIn("/issues/0", decision.body)
        self.assertEqual(self.holder()["owner"], "operator")

    def test_operator_late_release_before_scan_preserves_the_decision(self):
        self.take_as_operator()
        self.custody(custody.take, 1)
        self.clock.now += 330
        with open_project(self.project.database, clock=self.clock) as store:
            custody.operator_release(store, "window")
        (flag,) = self.flags()
        self.assertIn("5.5 minutes", flag["reason"])
        self.assertEqual(self.holder()["issue"], 1)
        (decision,) = self.listed()
        self.assertIn("Operator", decision.subject)
        self.assertEqual(self.flags(), [])
        self.assertEqual(self.listed(), [decision])

    def test_nudge_and_check_publish_one_decision_for_the_same_hold(self):
        started = self.clock.now
        self.clock.now += 301
        rendezvous = Barrier(2)
        publish = DecisionsStore.publish_custody

        def competing(store, decision, held):
            rendezvous.wait(timeout=5)
            return publish(store, decision, held)

        with patch.object(DecisionsStore, "publish_custody", competing), ThreadPoolExecutor(1) as pool:
            nudging = pool.submit(nudge, self.loop)
            (flag,) = self.flags()
            nudging.result(timeout=5)
        (decision,) = self.listed()
        self.assertEqual((flag["issue"], flag["at"], self.holder()["issue"]), (1, started + 300, 1))
        self.limit(4)
        self.assertEqual(self.flags(), [flag])
        self.assertEqual(self.listed(), [decision])

    def test_resolved_decision_for_a_released_hold_is_not_recreated(self):
        self.clock.now += 330
        self.custody(custody.release, 1)
        (flag,) = self.flags()
        self.assertEqual(flag["issue"], 1)
        (decision,) = self.listed()
        self.decisions.resolve(decision.message_id)
        nudge(self.loop)
        self.assertEqual((self.flags(), self.listed(), self.holder()["issue"]), ([], [], 2))

    def test_scans_discard_releases_inside_the_budget(self):
        for issue in self.sessions:
            self.custody(custody.release, issue)
        for scan in (lambda: nudge(self.loop), self.flags):
            for _ in range(32):
                self.assertTrue(self.custody(custody.take, 1)["granted"])
                self.clock.now += 2
                self.custody(custody.release, 1)
            with open_project(self.project.database) as store:
                self.assertGreaterEqual(len(custody_expiry.ended(store)), 32)
            scan()
            with open_project(self.project.database) as store:
                self.assertEqual(custody_expiry.ended(store), [])
                self.assertEqual(store._connection.execute("SELECT count(*) FROM custody_ended").fetchone()[0], 0)
            self.assertEqual(self.listed(), [])

    def test_release_during_failed_publication_preserves_the_claim_for_retry(self):
        self.clock.now += 301

        def fail(_store, _decision, held):
            self.assertTrue(held)
            self.custody(custody.release, 1)
            raise AccountsStoreError("decision database unavailable")

        with patch.object(DecisionsStore, "publish_custody", fail):
            self.assertEqual((self.flags(), self.listed()), ([], []))
        self.limit(10)
        (flag,) = self.flags()
        (decision,) = self.listed()
        self.assertEqual((flag["issue"], flag["reason"]), (1, "has held window for 5.01667 minutes of a 5 minute budget"))
        self.assertEqual(self.holder()["issue"], 2)
        self.assertEqual((self.flags(), self.listed()), ([], [decision]))

    def test_exit_scan_promotes_with_the_injected_clock(self):
        self.clock.now += 100
        session = self.sessions[1]
        with open_project(self.project.database, clock=self.clock) as store:
            with custody.preserve_handoff(store, 1, session):
                self.assertTrue(events.confirm_exit(self.project.database, session.dispatch, self.clock.now - 30))
                self.assertEqual(self.holder()["issue"], 1)
                wake(self.loop, self.project, store, {}, self.clock.now)
                self.assertEqual((self.holder()["issue"], self.holder()["since"]), (2, self.clock.now))
        self.assertEqual(self.flags(), [])
        self.clock.now += 301
        (flag,) = self.flags()
        self.assertEqual((flag["issue"], flag["at"]), (2, self.clock.now - 1))
