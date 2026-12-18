import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from time import time
from unittest import mock
from urllib.request import urlopen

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
            "attempts": 2, "retry_at": ahead,
        })
        self.recover()
        stored = self.record()
        self.assertEqual(stored["outcome"], "started")
        self.assertEqual((stored["attempts"], stored["error"], stored["retry_at"]), (0, None, None))
        self.assertGreater(stored["checked_at"], ahead)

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


if __name__ == "__main__":
    unittest.main()
