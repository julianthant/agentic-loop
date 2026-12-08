import faulthandler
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

import fleet.cli.serve as serve_module
from fleet.cli.serve import serve
from fleet.orca import OrcaError
from fleet.store import accounts as account_store
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.poller import Poller, Response
from fleet.tracking.api import make_server
from fleet.tracking.supervise.code import checkout_head, record_restart, restart_record, retry_delay
from tests.tracking.supervise.test_code import CodeCase


class RestartCase(CodeCase):
    def setUp(self):
        super().setUp()
        faulthandler.dump_traceback_later(60, exit=True)
        self.addCleanup(faulthandler.cancel_dump_traceback_later)
        self.now = time()
        self.serve = partial(serve, clock=lambda: self.now)
        record_restart(self.accounts, self.started, "exiting")
        self.args = Namespace(roots=[self.root], bind="127.0.0.1", port=0, host_name=[])
        self.sent = {}
        self.down = False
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
        if self.down:
            raise OrcaError("orca is down")
        return {"state": "completed", "receipt": {"messageId": "msg_1"}} if request in self.sent else {"state": "absent"}

    def send_mail(self, *, request, **message):
        self.assertNotIn(request, self.sent)
        self.sent[request] = message

    def wait_out(self, worker, deadline):
        Event().wait(0.2)
        self.assertFalse(worker.done())
        self.now = deadline
        self.assertEqual(worker.result(timeout=10), 0)

    @contextmanager
    def locked(self, mode):
        with self.accounts._check_state(write=True) as connection:
            connection.execute("ROLLBACK")
            connection.execute(f"BEGIN {mode}")
            yield

    def fail(self, error, *, reached=True):
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=error) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            self.assertEqual(executor.submit(self.serve, self.args).result(timeout=10), 0)
        self.assertEqual(setup.call_count, int(reached))

    def record(self):
        return restart_record(self.accounts, self.started)

    def run_the_supervisor_hook(self):
        for _ in range(500):
            if self.record()["outcome"] == "started":
                break
            Event().wait(0.01)
        serve_module.Supervisor.call_args.kwargs["on_stale"]()

    def drain(self):
        while not self.servers.empty():
            self.servers.get()

    def fail_locked(self, error, mode="IMMEDIATE"):
        self.drain()
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=error),
              ThreadPoolExecutor(max_workers=1) as executor):
            with self.locked(mode):
                worker = executor.submit(self.serve, self.args)
                self.servers.get(timeout=5)
                Event().wait(0.2)
                self.assertFalse(worker.done())
            self.assertEqual(worker.result(timeout=10), 0)

    def hold_then_release(self, mode, then):
        self.drain()
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=AssertionError("startup is not reached"))
              as setup, ThreadPoolExecutor(max_workers=1) as executor):
            with self.locked(mode):
                worker = executor.submit(self.serve, self.args)
                server = self.servers.get(timeout=5)
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                    shown = json.load(response)["restart"]
                Event().wait(0.2)
                self.assertFalse(worker.done())
            then(worker, server)
        setup.assert_not_called()
        return shown

    def recover(self, during=None):
        self.drain()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            if during:
                during()
            server.shutdown()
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

    def test_an_unreadable_first_receipt_waits_and_then_starts_normally(self):
        shown = self.hold_then_release("EXCLUSIVE", lambda worker, server: self.assertEqual(
            worker.result(timeout=10), 0))
        self.assertEqual(shown["outcome"], "unknown")
        self.assertEqual(self.record()["outcome"], "exiting")
        self.recover()

    def test_an_unreadable_retrying_receipt_keeps_its_deadline_count_and_error(self):
        deadline = self.now + 60
        record_restart(self.accounts, self.started, "retrying", error="offline", attempts=2, retry_at=deadline)
        self.hold_then_release("EXCLUSIVE", lambda worker, server: self.wait_out(worker, deadline))
        self.assertEqual((self.record()["attempts"], self.record()["error"], self.record()["retry_at"]),
                         (2, "offline", deadline))
        self.recover()

    def test_an_unreadable_failed_receipt_stays_status_only(self):
        record_restart(self.accounts, self.started, "failed", error="bind", attempts=1)

        def settle(worker, server):
            Event().wait(0.2)
            self.assertFalse(worker.done())
            server.shutdown()
            self.assertEqual(worker.result(timeout=10), 0)

        shown = self.hold_then_release("EXCLUSIVE", settle)
        self.assertEqual(shown["outcome"], "unknown")
        self.assertEqual((self.record()["outcome"], self.record()["error"]), ("failed", "bind"))

    def test_a_write_lock_after_the_read_keeps_the_count_and_the_actual_error(self):
        self.fail_locked(OSError("offline"))
        self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("retrying", 1))
        self.fail(OSError("still offline"))
        self.assertEqual(self.record()["attempts"], 2)
        self.assertIn("still offline", self.record()["error"])
        self.recover()

    def test_a_failed_first_github_read_is_retried_and_the_same_sha_recovers(self):
        github = FlakyGitHub()
        project = {"repository": "sample/first", "board": 2}
        with (mock.patch("fleet.cli.serve.GitHubTransport", return_value=github),
              mock.patch("fleet.cli.serve.Poller", Poller),
              mock.patch("fleet.cli.serve.projects_at", return_value=({}, [project]))):
            with ThreadPoolExecutor(max_workers=1) as executor:
                self.assertEqual(executor.submit(self.serve, self.args).result(timeout=10), 0)
            self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("retrying", 1))
            self.assertIn("first GitHub read", self.record()["error"])
            self.assertIn("OSError", self.record()["error"])
            github.up = True
            self.drain()
            with ThreadPoolExecutor(max_workers=1) as executor:
                worker = executor.submit(self.serve, self.args)
                self.servers.get(timeout=5).shutdown()
                self.assertEqual(worker.result(timeout=10), 0)
        self.assertEqual((self.record()["outcome"], self.record()["error"]), ("started", None))

    def test_the_status_server_reconciles_when_the_lock_clears(self):
        with (mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 60),
              mock.patch("fleet.cli.serve.projects_at", side_effect=OSError("offline")),
              ThreadPoolExecutor(max_workers=1) as executor):
            with self.locked("IMMEDIATE"):
                worker = executor.submit(self.serve, self.args)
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
        deadline = self.now + 60
        record_restart(self.accounts, self.started, "retrying", error="offline", attempts=2, retry_at=deadline)
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=AssertionError("startup is not due")) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            self.wait_out(executor.submit(self.serve, self.args), deadline)
        setup.assert_not_called()
        self.assertEqual((self.record()["attempts"], self.record()["error"]), (2, "offline"))
        self.recover()

    def test_a_start_that_died_midway_is_retried(self):
        record_restart(self.accounts, self.started, "starting")
        with ThreadPoolExecutor(max_workers=1) as executor:
            self.assertEqual(executor.submit(self.serve, self.args).result(timeout=5), 0)
        self.assertEqual(self.record()["outcome"], "retrying")

    def test_bind_failure_is_not_retried(self):
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])),
              mock.patch("fleet.cli.serve.make_server", side_effect=OSError("address in use"))):
            with self.assertRaises(OSError):
                self.serve(self.args)
        self.assertEqual(self.record()["outcome"], "failed")

    def test_delay_starts_at_thirty_seconds_doubles_and_stops_at_ten_minutes(self):
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30):
            self.assertEqual([retry_delay(n) for n in range(1, 8)], [30, 60, 120, 240, 480, 600, 600])


class FlakyGitHub:
    up = False

    def rest(self, path, etag, deadline=None):
        if not self.up:
            raise OSError("offline")
        return Response(200, {}, {"workflow_runs": []} if "/actions/runs?" in path else [])

    def graphql(self, query, variables):
        return Response(200, {}, {"data": {"rateLimit": {"cost": 1}, "nodes": []}})


class PartialDetailsGitHub(FlakyGitHub):
    up = True

    def rest(self, path, etag, deadline=None):
        if "/actions/runs?" not in path and "/issues?" in path:
            return Response(200, {}, [{"number": 1, "node_id": "I_1"}])
        return super().rest(path, etag, deadline)

    def graphql(self, query, variables):
        return Response(200, {}, {"data": {"rateLimit": {"cost": 1}, "nodes": [None]}})


class IsolatedReadFailureTest(RestartCase):
    def test_one_issue_with_incomplete_details_does_not_keep_the_server_down(self):
        project = {"repository": "sample/first", "board": 2}
        with (mock.patch("fleet.cli.serve.GitHubTransport", return_value=PartialDetailsGitHub()),
              mock.patch("fleet.cli.serve.Poller", Poller),
              mock.patch("fleet.cli.serve.projects_at", return_value=({}, [project]))):
            with ThreadPoolExecutor(max_workers=1) as executor:
                worker = executor.submit(self.serve, self.args)
                self.servers.get(timeout=5).shutdown()
                self.assertEqual(worker.result(timeout=10), 0)
        self.assertEqual((self.record()["outcome"], self.record()["error"]), ("started", None))


class LegacyReceiptTest(RestartCase):
    def write_legacy(self):
        self.accounts.record_check(f"serve_restart:{self.started}", {
            "checked_at": time(), "target": self.started, "outcome": "exiting", "error": None})

    def test_a_receipt_from_the_previous_code_still_reaches_the_wake_threshold(self):
        self.write_legacy()
        self.fail(OSError("offline"))
        self.assertEqual(self.record()["attempts"], 1)
        for _ in range(3):
            self.fail(OSError("offline"))
        self.orca.send_mail.assert_called_once()

    def test_stale_code_exits_after_a_legacy_receipt_even_when_the_wake_raises(self):
        self.write_legacy()
        self.orca.mail_receipt.side_effect = AttributeError("no such method")

        def moved():
            self.run_the_supervisor_hook()
            self.advance()
            serve_module.Supervisor.call_args.kwargs["on_stale"]()
            self.assertEqual(restart_record(self.accounts, checkout_head(self.root))["outcome"], "exiting")

        self.recover(during=moved)


class PendingWakeTest(RestartCase):
    def test_a_wake_pending_when_the_code_moves_is_delivered_once_by_the_replacement(self):
        for _ in range(3):
            self.fail(OSError("offline"))
        self.down = True

        def moving(*_):
            self.advance()
            raise OSError("offline")

        self.drain()
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=moving),
              ThreadPoolExecutor(max_workers=1) as executor):
            self.assertEqual(executor.submit(self.serve, self.args).result(timeout=10), 0)
        replacement = checkout_head(self.root)
        self.assertEqual(restart_record(self.accounts, replacement)["outcome"], "exiting")
        self.orca.send_mail.assert_not_called()
        self.down = False
        self.drain()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])),
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            for _ in range(500):
                if restart_record(self.accounts, replacement)["outcome"] == "started":
                    break
                Event().wait(0.01)
            hook = serve_module.Supervisor.call_args.kwargs["on_stale"]
            hook()
            hook()
            server.shutdown()
            self.assertEqual(worker.result(timeout=10), 0)
        self.orca.send_mail.assert_called_once()
        self.assertEqual(list(self.sent), [f"fleet:serve:restart-wake:{self.started}:0"])
        self.assertIn("offline", self.orca.send_mail.call_args.kwargs["body"])
        self.assertTrue(restart_record(self.accounts, replacement)["woken"])


class MovedHeadTest(RestartCase):
    def test_a_due_retry_waits_for_the_replacement_sha_to_be_recorded(self):
        deadline = self.now + 60
        record_restart(self.accounts, self.started, "retrying", error="offline", attempts=1, retry_at=deadline)
        self.drain()
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=AssertionError("not due")),
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            self.servers.get(timeout=5)
            with self.locked("IMMEDIATE"):
                self.advance()
                replacement = checkout_head(self.root)
                self.now = deadline
                Event().wait(0.2)
                self.assertFalse(worker.done())
                self.assertIsNone(restart_record(self.accounts, replacement))
            self.assertEqual(worker.result(timeout=10), 0)
        self.assertEqual(restart_record(self.accounts, replacement)["outcome"], "exiting")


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
        self.fail_locked(OSError("offline"))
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

    def test_zero_recipients_allow_a_new_delivery_to_a_replacement_orchestrator(self):
        def gone(**message):
            error = OrcaError("send left no message")
            error.receipt = {"recipients": 0}
            raise error

        self.orca.send_mail.side_effect = gone
        self.fail_times(4)
        self.assertFalse(self.record()["woken"])
        self.orca.send_mail.side_effect = self.send_mail
        self.fail_times(1)
        self.assertTrue(self.record()["woken"])
        self.assertEqual(list(self.sent), [f"fleet:serve:restart-wake:{self.started}:1"])

    def test_a_lost_reply_that_delivered_nobody_is_sent_again_under_a_new_key(self):
        def lost_reply(**message):
            self.orca.mail_receipt.side_effect = lambda request, **_: {
                "state": "completed", "receipt": {"recipients": 0}}
            raise OrcaError("timed out")

        self.orca.send_mail.side_effect = lost_reply
        self.fail_times(5)
        self.orca.send_mail.side_effect = self.send_mail
        self.orca.mail_receipt.side_effect = self.mail_receipt
        self.fail_times(1)
        self.assertTrue(self.record()["woken"])

    def test_a_wake_outage_is_settled_by_the_started_server_with_the_original_error(self):
        self.down = True
        self.fail_times(4)
        self.assertFalse(self.record()["woken"])
        self.down = False
        self.recover(during=self.run_the_supervisor_hook)
        self.assertTrue(self.record()["woken"])
        self.orca.send_mail.assert_called_once()
        self.assertIn("offline", self.orca.send_mail.call_args.kwargs["body"])

    def test_a_wake_that_raises_does_not_stop_the_retry(self):
        self.orca.mail_receipt.side_effect = AttributeError("no such method")
        self.fail_times(5)
        self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("retrying", 5))

    def test_nothing_is_sent_while_the_earlier_send_is_unsettled(self):
        self.orca.mail_receipt.side_effect = None
        self.orca.mail_receipt.return_value = {"state": "pending"}
        self.fail_times(5)
        self.orca.send_mail.assert_not_called()


if __name__ == "__main__":
    unittest.main()
