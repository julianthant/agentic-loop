import json
from unittest.mock import patch

from fleet.orca.adapter import OrcaError
from tests.cli.controls_support import ControlsCase


class RestartRequestTest(ControlsCase):
    def test_a_burned_worker_start_key_gets_one_replacement(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [incumbent] = self.leases()
        self.orca.stop_worker(incumbent.session.dispatch, terminal=incumbent.session.terminal)
        start = self.orca.start_worker
        attempted = []

        def reject_burned_key(**fields):
            attempted.append(fields["request"])
            if fields["request"] == attempted[0]:
                fields["before_start"]()
                raise OrcaError("Mutation request was already used with different input", "request_mismatch")
            return start(**fields)

        with patch.object(self.orca, "start_worker", reject_burned_key):
            code, output, error = self.fleet("restart", "7")

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(len(set(attempted)), 2)
        [successor] = self.leases()
        [worker] = self.live_workers()
        self.assertEqual(len(self.orca.workers), 2)
        self.assertEqual((successor.session.dispatch, successor.restarts), (worker["dispatchId"], 1))
        self.assertEqual(json.loads(output)["dispatch"], worker["dispatchId"])

    def test_retrying_after_a_lost_restart_receipt_replays_one_replacement(self):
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
        self.assertEqual(self.leases(), [incumbent])
        request = self.starts()[-1]["request"]

        code, output, error = self.fleet("restart", "7")

        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.starts()[-1]["request"], request)
        self.assertEqual(len(self.orca.workers), 2)
        [worker] = self.live_workers()
        self.assertEqual(json.loads(output)["dispatch"], worker["dispatchId"])
