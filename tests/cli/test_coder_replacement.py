from unittest.mock import patch

from fleet.config.machine import load_machine
from fleet.loop.run import Loop, Project
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, open_project
from tests.cli import test_handoff
from tests.cli.controls_support import REPO, ControlsCase
from tests.loop.run.support import drain_relays, quiet_pull


class CoderReplacementTest(ControlsCase):
    handoff = test_handoff.HandoffTest.handoff

    def replace(self, verb):
        return self.handoff() if verb == "handoff" else self.fleet("restart", "7")

    def check_loop(self):
        self.tracking.rows = self.tracking.rows[:1]
        project = Project(REPO, self.root, self.database, "main", {"mac": str(self.root)})
        loop = Loop([project], self.tracking, {"mac": self.orca}, self.accounts, load_machine() | {"paused": False},
                    run="run_fleet", pull=quiet_pull, read_usage=lambda: None)
        result = loop.check()
        loop.jobs.wait(5)
        drain_relays()
        return result

    def test_lost_reply_keeps_the_launch_in_custody_without_a_second_coder(self):
        for verb in ("handoff", "restart"):
            with self.subTest(verb=verb):
                self.setUp()
                self.allow_successor()
                self.assertEqual(self.fleet("start", "7")[0], 0)
                [old] = self.leases()
                start = self.orca.start_worker
                before = self.accounts.check_state("loop")["request_id"]

                def lose_reply(**fields):
                    fields.pop("before_start")()
                    self.assertEqual(self.live_workers(), [])
                    start(**fields)
                    raise OrcaError("reply lost", code="runtime_timeout")

                with patch.object(self.orca, "start_worker", lose_reply):
                    self.assertEqual(self.replace(verb)[0], 1)
                [decision] = DecisionsStore(self.accounts.path).list_decisions()
                self.assertIn("#7", decision.subject)
                self.assertIn("successor unconfirmed", decision.body)
                self.assertFalse(self.leases()[0].exited)
                self.assertEqual(self.accounts.check_state("loop")["request_id"], before)
                request = self.starts()[-1]["request"]
                with open_project(self.database) as store:
                    self.assertEqual(store.replacement_request(old.session.dispatch), request)
                [successor] = self.live_workers()
                with patch.object(self.orca, "start_worker", wraps=start) as launch:
                    [flag] = self.check_loop()["decisions"]
                    launch.assert_not_called()
                self.assertEqual(flag["issue"], 7)
                self.assertIn("successor unconfirmed", flag["reason"])
                self.assertEqual(self.live_workers(), [successor])
                with open_project(self.database) as store:
                    self.assertEqual(store.replacement_request(old.session.dispatch), request)

    def test_ending_the_round_clears_the_seat_refusal(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.assertEqual(self.handoff()[0], 75)
        [old] = self.leases()
        with open_project(self.database) as store:
            store.delete_lease(7, "coder", session=old.session)
        self.tracking.rows[0]["state"] = "closed"
        self.check_loop()
        self.assertEqual(DecisionsStore(self.accounts.path).list_decisions(), [])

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
                self.assertEqual(self.fleet("start", "7")[0], 0)
                self.assertEqual(self.replace(verb)[0], 75)
                [refusal] = DecisionsStore(self.accounts.path).list_decisions()
                self.allow_successor()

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
                self.assertNotEqual(decision.message_id, refusal.message_id)
                self.assertEqual(self.fleet("restart", "7")[0], 0)
                [worker] = self.live_workers()
                self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])
                self.assertEqual(DecisionsStore(self.accounts.path).list_decisions(), [])
