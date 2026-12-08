import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import mock

import fleet.cli.serve as serve_module
from fleet.orca import OrcaError
from fleet.tracking.supervise.code import checkout_head, record_restart, restart_record
from tests.tracking.supervise.test_restart import RestartCase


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
