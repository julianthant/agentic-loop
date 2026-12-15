import json
from unittest.mock import patch

from fleet.orca.adapter import OrcaError
from tests.cli.controls_support import REPO, ControlsCase


class RestartRequestTest(ControlsCase):
    def test_a_burned_worker_start_key_gets_one_replacement(self):
        self.allow_successor()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [incumbent] = self.leases()
        self.orca.stop_worker(incumbent.session.dispatch, terminal=incumbent.session.terminal)
        start = self.orca.start_worker
        attempted = []

        def reject_burned_key(**fields):
            fields.pop("before_start")()
            attempted.append(fields["request"])
            if fields["request"] == attempted[0]:
                raise OrcaError("Mutation request was already used with different input", "request_mismatch")
            return start(**fields)

        with patch.object(self.orca, "start_worker", reject_burned_key):
            code, output, error = self.fleet("restart", "7")

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(len(attempted), 2)
        self.assertEqual(len(set(attempted)), 2)
        self.assertNotEqual(attempted[0], f"fleet:{REPO}#7:coder:{incumbent.started_at!r}:1")
        [successor] = self.leases()
        [worker] = self.live_workers()
        self.assertEqual(len(self.orca.workers), 2)
        self.assertEqual((successor.session.dispatch, successor.restarts), (worker["dispatchId"], 1))
        self.assertEqual(json.loads(output)["dispatch"], worker["dispatchId"])

    def test_retrying_after_a_lost_restart_receipt_replays_one_replacement(self):
        self.allow_successor()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [incumbent] = self.leases()
        self.orca.stop_worker(incumbent.session.dispatch, terminal=incumbent.session.terminal)
        start = self.orca.start_worker

        def lose_receipt(**fields):
            start(**fields)
            raise OrcaError("response lost")

        with patch.object(self.orca, "start_worker", lose_receipt):
            code, _, error = self.fleet("restart", "7")
        self.assertEqual(code, 1)
        self.assertIn("response lost", error)
        [still_leased] = self.leases()
        self.assertEqual((still_leased.session, still_leased.restarts), (incumbent.session, incumbent.restarts))
        request = self.starts()[-1]["request"]

        code, output, error = self.fleet("restart", "7")

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.starts()[-1]["request"], request)
        self.assertEqual(len(self.orca.workers), 2)
        [worker] = self.live_workers()
        self.assertEqual(json.loads(output)["dispatch"], worker["dispatchId"])

    def test_a_reserved_legacy_collision_waits_for_proof_that_the_worker_stopped(self):
        self.allow_successor()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [incumbent] = self.leases()
        self.orca.stop_worker(incumbent.session.dispatch, terminal=incumbent.session.terminal)
        start = self.orca.start_worker
        legacy = f"fleet:{REPO}#7:coder:{incumbent.started_at!r}:1"

        def lose_legacy_receipt(**fields):
            start(**fields)
            raise OrcaError("response lost")

        with (patch("fleet.cli.restart.restart_request_key", return_value=legacy),
              patch("fleet.loop.run.restart.restart_request_key", return_value=legacy),
              patch.object(self.orca, "start_worker", lose_legacy_receipt)):
            self.assertEqual(self.fleet("restart", "7")[0], 1)
        [unleased] = self.live_workers()

        def reject_legacy_key(**fields):
            if fields["request"] == legacy:
                fields["before_start"]()
                raise OrcaError("request already used with different input", "request_mismatch")
            return start(**fields)

        with patch.object(self.orca, "start_worker", reject_legacy_key):
            with patch.object(self.orca, "call", return_value={"state": "pending"}):
                code, _, error = self.fleet("restart", "7")
            self.assertEqual(code, 1)
            self.assertIn("request already used", error)
            self.assertEqual(self.live_workers(), [unleased])
            self.orca.stop_worker(unleased["dispatchId"], terminal=unleased["terminal"])

            def inspect(*args):
                if args[:2] == ("orchestration", "request-show"):
                    return {"state": "completed", "method": "orchestration.workerStart",
                            "receipt": {"dispatchId": unleased["dispatchId"]}}
                self.assertEqual(args, ("orchestration", "worker-show", "--dispatch", unleased["dispatchId"], "--full"))
                return {"worker": {"state": "stopped"}}

            with patch.object(self.orca, "call", inspect):
                code, output, error = self.fleet("restart", "7")

        self.assertEqual((code, error), (0, ""))
        [worker] = self.live_workers()
        self.assertEqual(json.loads(output)["dispatch"], worker["dispatchId"])
        self.assertEqual(len(self.orca.workers), 3)
