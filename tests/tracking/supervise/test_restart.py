import faulthandler
import json
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from queue import Queue
from threading import Event
from time import time
from unittest import mock
from urllib.request import urlopen

from fleet.cli.serve import serve
from fleet.orca import OrcaError
from fleet.tracking.api import make_server
from fleet.tracking.supervise.code import record_restart, restart_record, retry_delay
from tests.tracking.supervise.test_code import CodeCase


class RestartCase(CodeCase):
    def setUp(self):
        super().setUp()
        faulthandler.dump_traceback_later(60, exit=True)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        self.now = time()
        self.serve = partial(serve, clock=lambda: self.now)
        record_restart(self.accounts, self.started, "exiting")
        self.args = Namespace(roots=[self.root], bind="127.0.0.1", port=0, host_name=[], roadmap_only=False)
        self.sent = {}
        self.down = False
        self.orca = mock.Mock()
        self.orca.call.return_value = {"terminals": [{"title": "orchestrator", "handle": "orchestrator-pane"}]}
        self.orca.mail_receipt.side_effect = self.mail_receipt
        self.orca.send_mail.side_effect = self.send_mail
        self.servers = Queue()
        poller = mock.Mock()
        poller.return_value.status.return_value = {}
        for target, value in (("fleet.cli.serve.config_dir", mock.Mock(return_value=self.accounts.path.parent)),
                              ("fleet.cli.serve.CODE_ROOT", self.root),
                              ("fleet.cli.serve.started_by_launchd", mock.Mock(return_value=True)),
                              ("fleet.cli.serve.Orca", mock.Mock(return_value=self.orca)),
                              ("fleet.cli.serve.Poller", poller),
                              ("fleet.cli.serve.Supervisor", mock.Mock()),
                              ("fleet.cli.serve.load_machine", mock.Mock()),
                              ("fleet.cli.serve.make_server", self.capture),
                              ("fleet.cli.serve.INTERVAL", 0.01),
                              ("fleet.tracking.supervise.code.RETRY_FIRST", 0)):
            self.enterContext(mock.patch(target, value))
        self.enterContext(mock.patch.dict("os.environ", {"GH_TOKEN": "fixture", "FLEET_API_TOKEN": ""}))

    def capture(self, *args, **kwargs):
        server = make_server(*args, **kwargs)
        self.servers.put(server)
        return server

    def mail_receipt(self, request, **_):
        if self.down:
            raise OrcaError("orca is down")
        return {"state": "completed", "receipt": {"messageId": "msg_1"}} if request in self.sent else {"state": "absent"}

    def send_mail(self, *, request, **message):
        self.assertNotIn(request, self.sent)
        self.sent[request] = message

    def fail_start(self, error=None):
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=error or OSError("offline")),
              ThreadPoolExecutor(max_workers=1) as executor):
            self.assertEqual(executor.submit(self.serve, self.args).result(timeout=10), 0)

    def record(self):
        return restart_record(self.accounts, self.started)

    def recover(self):
        while not self.servers.empty():
            self.servers.get()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                    shown = json.load(response)["restart"]
            finally:
                server.shutdown()
            self.assertEqual(worker.result(timeout=10), 0)
        setup.assert_called_once()
        self.assertEqual((shown["outcome"], shown["attempts"], shown["error"]), ("started", 0, None))
        self.assertEqual(self.record(), shown)


class RetriedRestartTest(RestartCase):
    def test_roadmap_only_serves_status_without_starting_the_loop_or_sending_alerts(self):
        self.args.roadmap_only = True
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])),
              mock.patch("fleet.cli.serve.Supervisor") as supervisor,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                    self.assertEqual(json.load(response)["sources"], {})
            finally:
                server.shutdown()
            self.assertEqual(worker.result(timeout=10), 0)
        supervisor.return_value.run.assert_not_called()
        self.assertFalse(self.sent)

    def test_a_token_missing_on_the_first_start_and_present_on_the_second_recovers(self):
        with mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": "",
                                            "FLEET_TOKEN_ERROR": "keyring timed out"}):
            self.fail_start(AssertionError("projects are not reached"))
        self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("failed", 1))
        self.assertIn("keyring timed out", self.record()["error"])
        self.recover()

    def test_each_failed_start_keeps_the_count_and_the_latest_error(self):
        for attempt, error in enumerate((OSError("network is unreachable"), ValueError("Startup fault")), start=1):
            self.fail_start(error)
            self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("failed", attempt))
            self.assertIn(str(error), self.record()["error"])
        self.recover()

    def test_the_status_server_answers_until_the_backoff_ends_then_exits(self):
        with (mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30),
              mock.patch("fleet.cli.serve.projects_at", side_effect=OSError("offline")),
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                    shown = json.load(response)["restart"]
                self.assertEqual((shown["outcome"], shown["attempts"], shown["retry_at"]), ("failed", 1, self.now + 30))
                self.assertIn("offline", shown["error"])
                self.now += 29
                Event().wait(0.2)
                self.assertFalse(worker.done())
                self.now += 1
                self.assertEqual(worker.result(timeout=10), 0)
            finally:
                server.shutdown()
        self.recover()

    def test_a_start_that_died_midway_counts_as_a_failed_attempt(self):
        record_restart(self.accounts, self.started, "starting", attempts=1)
        with (mock.patch("fleet.cli.serve.projects_at") as setup, ThreadPoolExecutor(max_workers=1) as executor):
            self.assertEqual(executor.submit(self.serve, self.args).result(timeout=10), 0)
        setup.assert_not_called()
        self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("failed", 2))
        self.recover()

    def test_a_start_in_progress_is_recorded_as_starting(self):
        seen = []
        self.fail_start(lambda roots: seen.append(self.record()["outcome"]) or 1 / 0)
        self.assertEqual((seen, self.record()["outcome"]), (["starting"], "failed"))

    def test_delay_starts_at_thirty_seconds_doubles_and_stops_at_ten_minutes(self):
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30):
            self.assertEqual([retry_delay(n) for n in range(1, 8)], [30, 60, 120, 240, 480, 600, 600])


class RestartWakeTest(RestartCase):
    def test_three_failed_starts_wake_the_orchestrator_once_with_the_error(self):
        for _ in range(2):
            self.fail_start()
        self.orca.send_mail.assert_not_called()
        self.fail_start(OSError("still offline"))
        self.fail_start()
        [message] = self.sent.values()
        self.assertEqual(message["to"], "orchestrator-pane")
        self.assertIn("still offline", message["body"])
        self.assertTrue(self.record()["woken"])
        self.recover()

    def test_a_wake_orca_could_not_take_is_sent_by_the_next_failed_start(self):
        self.down = True
        for _ in range(3):
            self.fail_start()
        self.assertEqual((self.sent, self.record()["woken"]), ({}, False))
        self.down = False
        self.fail_start()
        self.fail_start()
        self.assertEqual(len(self.sent), 1)

    def test_a_wake_delivered_to_nobody_is_sent_again_under_a_new_request(self):
        self.orca.mail_receipt.side_effect = None
        self.orca.mail_receipt.return_value = {"state": "completed", "receipt": {"recipients": 0}}
        for _ in range(3):
            self.fail_start()
        self.assertEqual((self.sent, self.record()["woken"]), ({}, False))
        self.assertGreater(self.record()["wake_round"], 0)


class LegacyReceiptTest(RestartCase):
    def write_legacy(self, outcome, error=None):
        self.accounts.record_check(f"serve_restart:{self.started}", {
            "checked_at": time(), "target": self.started, "outcome": outcome, "error": error})

    def test_an_old_shape_receipt_reads_with_the_new_fields_unset(self):
        self.write_legacy("exiting")
        record = self.record()
        self.assertEqual((record["attempts"], record["retry_at"], record["woken"]), (0, None, False))
        self.fail_start()
        self.assertEqual(self.record()["attempts"], 1)
        self.recover()

    def test_a_failure_latched_by_the_previous_code_is_tried_again(self):
        self.write_legacy("failed", "Fleet tracking failed to start. See the serve log.")
        self.recover()


if __name__ == "__main__":
    unittest.main()
