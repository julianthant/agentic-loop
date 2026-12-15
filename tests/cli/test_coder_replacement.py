from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.store import DecisionsStore, open_project
from tests.cli import test_handoff
from tests.cli.controls_support import ControlsCase


class CoderReplacementTest(ControlsCase):
    handoff = test_handoff.HandoffTest.handoff

    def replace(self, verb):
        return self.handoff() if verb == "handoff" else self.fleet("restart", "7")

    def test_full_account_keeps_the_incumbent_and_reports_one_refusal(self):
        for verb in ("handoff", "restart"):
            with self.subTest(verb=verb):
                self.setUp()
                self.assertEqual(self.fleet("start", "7")[0], 0)
                [old] = self.leases()
                for _ in range(2):
                    self.assertEqual(self.replace(verb)[0], 75)
                self.assertEqual(self.live_workers(), self.orca.workers)
                self.assertEqual(len(self.live_workers()), 1)
                self.assertEqual(self.leases()[0].session, old.session)
                self.assertFalse(any(name == "stop_worker" for name, _ in self.orca.calls))
                [decision] = DecisionsStore(self.accounts.path).list_decisions()
                self.assertIn("#7", decision.subject)
                self.assertIn("no free sessions", decision.body)
                with open_project(self.database) as store:
                    self.assertIsNone(store.replacement_request(old.session.dispatch))

    def test_refusal_after_reservation_and_fence_requeues_one_coder(self):
        for verb in ("handoff", "restart"):
            with self.subTest(verb=verb):
                self.setUp()
                self.allow_successor()
                self.assertEqual(self.fleet("start", "7")[0], 0)

                def refuse(**fields):
                    fields["before_start"]()
                    self.assertEqual(self.live_workers(), [])
                    error = OrcaError("successor refused")
                    error.refused = True
                    raise error

                with patch.object(self.orca, "start_worker", refuse):
                    self.assertEqual(self.replace(verb)[0], 1)
                [old] = self.leases()
                self.assertTrue(old.exited)
                with open_project(self.database) as store:
                    self.assertIsNone(store.replacement_request(old.session.dispatch))
                [decision] = DecisionsStore(self.accounts.path).list_decisions()
                self.assertIn("#7", decision.subject)
                self.assertIn("successor refused", decision.body)
                self.assertEqual(self.fleet("restart", "7")[0], 0)
                [worker] = self.live_workers()
                self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])
                self.assertEqual(DecisionsStore(self.accounts.path).list_decisions(), [])
