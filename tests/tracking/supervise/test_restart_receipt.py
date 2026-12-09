import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from time import time
from unittest import mock
from urllib.request import urlopen

from fleet.tracking.supervise.code import checkout_head, restart_record, wake_request
from tests.tracking.supervise.test_restart import RestartCase


class RestartReceiptTest(RestartCase):
    def status(self, server):
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
            return json.load(response)["restart"]

    def finish(self, worker, server):
        server.shutdown()
        self.assertEqual(worker.result(timeout=15), 0)

    def lock_store(self, seconds, ready):
        holder = self.accounts._connect()
        connection = holder.__enter__()
        try:
            connection.execute("BEGIN EXCLUSIVE")
            ready.set()
            Event().wait(seconds)
        finally:
            holder.__exit__(None, None, None)

    def test_a_stored_time_ahead_of_the_clock_still_records_started(self):
        ahead = time() + 100_000
        self.accounts.record_check(f"serve_restart:{self.started}", {
            "checked_at": ahead, "target": self.started, "outcome": "exiting", "error": "old failure",
            "attempts": 2, "retry_at": ahead, "woken": False, "wake_round": 0,
        })
        self.recover()
        stored = self.record()
        self.assertEqual(stored["outcome"], "started")
        self.assertEqual((stored["attempts"], stored["error"], stored["retry_at"]), (0, None, None))
        self.assertGreater(stored["checked_at"], ahead)
        self.assertFalse(stored["woken"])

    def test_a_locked_read_keeps_the_saved_attempt_and_backoff(self):
        from fleet.tracking.supervise.code import record_restart
        record_restart(self.accounts, self.started, "failed", attempts=2, error="saved outage",
                       retry_at=self.now + 100)
        ready = Event()
        locker = Thread(target=self.lock_store, args=(6, ready))
        locker.start()
        self.assertTrue(ready.wait(5))
        try:
            with (mock.patch("fleet.cli.serve.projects_at") as setup,
                  ThreadPoolExecutor(max_workers=1) as executor):
                worker = executor.submit(self.serve, self.args)
                server = self.servers.get(timeout=20)
                try:
                    shown = self.status(server)
                    self.assertEqual((shown["outcome"], shown["attempts"], shown["error"], shown["retry_at"]),
                                     ("failed", 2, "saved outage", self.now + 100))
                    self.assertEqual(self.record(), shown)
                    self.assertFalse(worker.done())
                finally:
                    self.finish(worker, server)
            setup.assert_not_called()
        finally:
            locker.join(timeout=10)

    def test_a_locked_failure_write_lands_before_exit_and_the_replacement_resumes_it(self):
        ready = Event()

        def fail(roots):
            self.locker = Thread(target=self.lock_store, args=(6, ready))
            self.locker.start()
            if not ready.wait(5):
                raise OSError("the receipt database stayed unlocked")
            raise OSError("offline")

        try:
            with (mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30),
                  mock.patch("fleet.cli.serve.projects_at", side_effect=fail),
                  ThreadPoolExecutor(max_workers=1) as executor):
                worker = executor.submit(self.serve, self.args)
                server = self.servers.get(timeout=20)
                try:
                    shown = self.status(server)
                    self.assertEqual(shown["attempts"], 1)
                    self.assertIn("offline", shown["error"])
                    self.locker.join(timeout=10)
                    stored = self.record()
                    for _ in range(50):
                        stored = self.record()
                        if stored["outcome"] == "failed" and stored["attempts"] == 1 and stored["retry_at"]:
                            break
                        Event().wait(0.1)
                    self.assertEqual(stored["outcome"], "failed")
                    self.assertEqual(stored["attempts"], 1)
                    self.assertIn("offline", stored["error"])
                    self.assertEqual(stored["retry_at"], self.now + 30)
                    self.assertFalse(worker.done())
                finally:
                    self.finish(worker, server)
        finally:
            if getattr(self, "locker", None) is not None:
                self.locker.join(timeout=10)

        while not self.servers.empty():
            self.servers.get()
        with (mock.patch("fleet.cli.serve.projects_at") as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                shown = self.status(server)
                self.assertEqual((shown["outcome"], shown["attempts"]), ("failed", 1))
                self.assertIn("offline", shown["error"])
                self.assertEqual(self.record()["attempts"], 1)
                self.assertFalse(worker.done())
            finally:
                self.finish(worker, server)
        setup.assert_not_called()

    def test_reentry_waits_out_a_saved_deadline_and_then_starts(self):
        from fleet.tracking.supervise.code import record_restart
        record_restart(self.accounts, self.started, "failed", attempts=2, error="saved outage",
                       retry_at=self.now + 30)
        with (mock.patch("fleet.cli.serve.projects_at") as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                shown = self.status(server)
                self.assertEqual((shown["outcome"], shown["attempts"], shown["retry_at"]),
                                 ("failed", 2, self.now + 30))
                self.assertEqual(self.record()["attempts"], 2)
                self.assertFalse(worker.done())
            finally:
                self.finish(worker, server)
        setup.assert_not_called()

        self.now += 31
        while not self.servers.empty():
            self.servers.get()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                self.assertEqual(self.status(server)["outcome"], "started")
            finally:
                self.finish(worker, server)
        setup.assert_called_once()
        self.assertEqual((self.record()["outcome"], self.record()["attempts"], self.record()["error"]),
                         ("started", 0, None))


class PendingWakeTest(RestartCase):
    def status(self, server):
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
            return json.load(response)["restart"]

    def finish(self, worker, server):
        server.shutdown()
        self.assertEqual(worker.result(timeout=15), 0)

    def test_an_unresolved_wake_keeps_its_key_and_error_through_a_later_failure(self):
        self.orca.mail_receipt.side_effect = lambda request, **_: {"state": "running"}
        self.fail_start()
        self.fail_start()
        self.fail_start(OSError("token rejected"))
        pending = self.record()
        self.assertEqual(self.sent, {})
        self.assertEqual((pending["attempts"], pending["woken"], pending["wake_round"]), (3, False, 0))
        self.assertIn("token rejected", pending["error"])
        self.orca.mail_receipt.side_effect = self.mail_receipt
        self.fail_start(OSError("disk full"))
        key = wake_request(self.record() | {"woken": False})
        self.assertEqual(list(self.sent), [key])
        self.assertEqual(key, f"fleet:serve:restart-wake:{self.started}:0")
        self.assertIn("token rejected", self.record()["error"])
        self.assertNotIn("disk full", self.record()["error"])
        self.assertIn("token rejected", self.sent[key]["body"])

    def test_a_pending_wake_survives_recovery_and_a_checkout_change_until_one_delivery(self):
        self.down = True
        self.fail_start()
        self.fail_start()
        self.fail_start(OSError("token rejected"))
        pending = self.record()
        self.assertEqual((pending["attempts"], pending["woken"], pending["wake_round"]), (3, False, 0))
        self.assertIn("token rejected", pending["error"])
        key = f"fleet:serve:restart-wake:{self.started}:0"

        while not self.servers.empty():
            self.servers.get()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                shown = self.status(server)
                self.assertEqual(shown["outcome"], "started")
                self.assertIn("token rejected", shown["error"])
                self.assertFalse(shown["woken"])
                self.assertEqual((shown["attempts"], shown["wake_round"]), (3, 0))
                self.assertEqual(self.record()["error"], shown["error"])
                self.advance()
                self.assertEqual(worker.result(timeout=10), 0)
            finally:
                server.shutdown()
        setup.assert_called_once()
        self.assertEqual(self.sent, {})
        self.assertEqual(self.record()["outcome"], "started")
        moved = checkout_head(self.root)
        carried = restart_record(self.accounts, moved)
        self.assertNotEqual(moved, self.started)
        self.assertEqual(carried["outcome"], "exiting")
        self.assertEqual(carried["wake_target"], self.started)
        self.assertEqual((carried["wake_round"], carried["woken"], carried["attempts"]), (0, False, 3))
        self.assertIn("token rejected", carried["error"])

        self.down = False
        while not self.servers.empty():
            self.servers.get()
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])),
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                for _ in range(50):
                    if key in self.sent:
                        break
                    Event().wait(0.05)
                self.assertEqual(list(self.sent), [key])
                self.assertIn("token rejected", self.sent[key]["body"])
                self.assertEqual(self.status(server)["outcome"], "started")
                Event().wait(0.2)
                self.assertEqual(list(self.sent), [key])
                delivered = restart_record(self.accounts, moved)
                self.assertTrue(delivered["woken"])
                self.assertEqual(delivered["wake_target"], self.started)
            finally:
                self.finish(worker, server)


if __name__ == "__main__":
    unittest.main()
