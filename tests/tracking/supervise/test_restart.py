import json
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from queue import Queue
from threading import Event
from time import time
from unittest import mock
from urllib.request import urlopen

from fleet.cli.serve import serve
from fleet.orca import OrcaError
from fleet.store import accounts as account_store
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.api import make_server
from fleet.tracking.supervise.code import record_restart, restart_record, retry_delay
from tests.tracking.supervise.test_code import CodeCase


class RestartCase(CodeCase):
    def setUp(self):
        super().setUp()
        record_restart(self.accounts, self.started, "exiting")
        self.args = Namespace(roots=[self.root], bind="127.0.0.1", port=0, host_name=[])
        self.sent = {}
        self.orca = mock.Mock()
        self.orca.call.return_value = {"terminals": [{"title": "orchestrator", "handle": "orchestrator-pane"}]}
        self.orca.mail_receipt.side_effect = self.mail_receipt
        self.orca.send_mail.side_effect = self.send_mail
        self.servers = Queue()
        for target, value in (("fleet.cli.serve.config_dir", mock.Mock(return_value=self.accounts.path.parent)),
                              ("fleet.cli.serve.CODE_ROOT", self.root),
                              ("fleet.cli.serve.started_by_launchd", mock.Mock(return_value=True)),
                              ("fleet.cli.serve.Orca", mock.Mock(return_value=self.orca)),
                              ("fleet.cli.serve.Poller", mock.Mock()),
                              ("fleet.cli.serve.Supervisor", mock.Mock()),
                              ("fleet.cli.serve.load_machine", mock.Mock()),
                              ("fleet.cli.serve.make_server", self.capture),
                              ("fleet.cli.serve.INTERVAL", 0.01),
                              ("fleet.store.accounts.sqlite3.connect",
                               partial(account_store.sqlite3.connect, timeout=0.05)),
                              ("fleet.tracking.supervise.code.RETRY_FIRST", 0)):
            self.enterContext(mock.patch(target, value))
        self.enterContext(mock.patch.dict("os.environ", {"GH_TOKEN": "fixture"}))

    def capture(self, *args, **kwargs):
        server = make_server(*args, **kwargs)
        self.servers.put(server)
        return server

    def mail_receipt(self, request, **_):
        return {"state": "completed", "receipt": {"messageId": "msg_1"}} if request in self.sent else {"state": "absent"}

    def send_mail(self, *, request, **message):
        self.assertNotIn(request, self.sent)
        self.sent[request] = message

    @contextmanager
    def locked(self, mode):
        with self.accounts._check_state(write=True) as connection:
            connection.execute("ROLLBACK")
            connection.execute(f"BEGIN {mode}")
            yield

    def fail(self, error, *, reached=True):
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=error) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            self.assertEqual(executor.submit(serve, self.args).result(timeout=10), 0)
        self.assertEqual(setup.call_count, int(reached))

    def record(self):
        return restart_record(self.accounts, self.started)

    def recover(self):
        while not self.servers.empty():
            self.servers.get()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(serve, self.args)
            self.servers.get(timeout=5).shutdown()
            self.assertEqual(worker.result(timeout=10), 0)
        setup.assert_called_once()
        self.assertEqual(self.record()["outcome"], "started")


class RetriedRestartTest(RestartCase):
    def test_transient_failures_exit_for_another_attempt_and_keep_count_and_error(self):
        locked = AccountsStoreError("Could not access the account store")
        locked.__cause__ = RuntimeError("database is locked")
        for attempt, (error, shown) in enumerate((
                (OSError("network is unreachable"), "network is unreachable"),
                (locked, "database is locked"),
                (ValueError("Startup fault"), "Startup fault")), start=1):
            self.fail(error)
            self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("retrying", attempt))
            self.assertIn(shown, self.record()["error"])

    def test_missing_token_names_the_cause(self):
        with mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": "",
                                            "FLEET_TOKEN_ERROR": "keyring timed out"}):
            self.fail(AssertionError("projects are not reached"), reached=False)
        self.assertEqual(self.record()["outcome"], "retrying")
        self.assertIn("keyring timed out", self.record()["error"])

    def test_a_locked_receipt_database_is_retried_and_recovers_at_the_same_sha(self):
        with self.locked("EXCLUSIVE"):
            self.fail(lambda roots: self.accounts.check_state("probe"))
        self.fail(OSError("offline"))
        self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("retrying", 2))
        self.recover()

    def test_a_lock_taken_after_the_read_keeps_the_count_and_the_actual_error(self):
        with self.locked("IMMEDIATE"):
            self.fail(OSError("offline"))
        self.assertEqual(self.record()["outcome"], "exiting")
        self.fail(OSError("still offline"))
        self.assertEqual(self.record()["attempts"], 2)
        self.assertIn("still offline", self.record()["error"])

    def test_the_status_server_reconciles_when_the_lock_clears(self):
        with (mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 60),
              mock.patch("fleet.cli.serve.projects_at", side_effect=OSError("offline")),
              ThreadPoolExecutor(max_workers=1) as executor):
            with self.locked("IMMEDIATE"):
                worker = executor.submit(serve, self.args)
                server = self.servers.get(timeout=5)
            try:
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                    self.assertEqual(json.load(response)["restart"]["attempts"], 1)
                for _ in range(200):
                    if self.record()["outcome"] == "retrying":
                        break
                    Event().wait(0.02)
                self.assertEqual((self.record()["attempts"], self.record()["outcome"]), (1, "retrying"))
            finally:
                server.shutdown()
            self.assertEqual(worker.result(timeout=10), 0)

    def test_a_start_before_the_deadline_waits_and_one_after_it_recovers(self):
        deadline = time() + 1
        record_restart(self.accounts, self.started, "retrying", error="offline", attempts=2, retry_at=deadline)
        self.fail(AssertionError("startup is not due"), reached=False)
        self.assertGreaterEqual(time(), deadline)
        self.assertEqual((self.record()["attempts"], self.record()["error"]), (2, "offline"))
        self.recover()

    def test_a_start_that_died_midway_is_retried(self):
        record_restart(self.accounts, self.started, "starting")
        with ThreadPoolExecutor(max_workers=1) as executor:
            self.assertEqual(executor.submit(serve, self.args).result(timeout=5), 0)
        self.assertEqual(self.record()["outcome"], "retrying")

    def test_bind_failure_is_not_retried(self):
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])),
              mock.patch("fleet.cli.serve.make_server", side_effect=OSError("address in use"))):
            with self.assertRaises(OSError):
                serve(self.args)
        self.assertEqual(self.record()["outcome"], "failed")

    def test_delay_starts_at_thirty_seconds_doubles_and_stops_at_ten_minutes(self):
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30):
            self.assertEqual([retry_delay(n) for n in range(1, 8)], [30, 60, 120, 240, 480, 600, 600])


class RestartWakeTest(RestartCase):
    def fail_times(self, count):
        for _ in range(count):
            self.fail(OSError("offline"))

    def test_orchestrator_is_woken_on_the_third_failed_retry_and_only_once(self):
        self.fail_times(3)
        self.orca.send_mail.assert_not_called()
        self.fail_times(1)
        self.orca.send_mail.assert_called_once()
        message = self.orca.send_mail.call_args.kwargs
        self.assertEqual((message["to"], message["kind"]), ("orchestrator-pane", "handoff"))
        self.assertIn("offline", message["body"])
        self.fail_times(1)
        self.orca.send_mail.assert_called_once()

    def test_a_failed_acknowledgement_write_does_not_send_again(self):
        self.fail_times(3)
        with self.locked("IMMEDIATE"):
            self.fail_times(1)
        self.fail_times(1)
        self.orca.send_mail.assert_called_once()
        self.assertTrue(self.record()["woken"])

    def test_an_uncertain_send_is_settled_from_its_receipt(self):
        def lost_reply(**message):
            self.send_mail(**message)
            raise OrcaError("timed out")

        self.orca.send_mail.side_effect = lost_reply
        self.fail_times(4)
        self.assertFalse(self.record()["woken"])
        self.fail_times(1)
        self.orca.send_mail.assert_called_once()
        self.assertTrue(self.record()["woken"])

    def test_nothing_is_sent_while_the_earlier_send_is_unsettled(self):
        self.orca.mail_receipt.side_effect = None
        self.orca.mail_receipt.return_value = {"state": "pending"}
        self.fail_times(5)
        self.orca.send_mail.assert_not_called()


if __name__ == "__main__":
    unittest.main()
