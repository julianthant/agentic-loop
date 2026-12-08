import tempfile
import unittest
from pathlib import Path
from threading import Event, Thread
from http.client import HTTPConnection
from unittest import mock

from fleet.github.checkout import git
from fleet.store.accounts import AccountsStore
from fleet.tracking.supervise.code import (
    InFlight, exit_when_stale, record_loop_start, report, stale_loop_notice, CodeTracking, checkout_head,
)


class CodeCase(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = directory / "checkout"
        self.init_checkout(self.root)
        self.started = checkout_head(self.root)
        self.accounts = AccountsStore(directory / "accounts.sqlite3")

    def init_checkout(self, root):
        root.mkdir()
        self.git("init", "-q", root=root)
        self.git("config", "user.name", "Fleet Tests", root=root)
        self.git("config", "user.email", "fleet@localhost", root=root)
        self.git("commit", "--allow-empty", "-m", "first", root=root)

    def git(self, *args, root=None):
        code, output = git(root or self.root, *args)
        self.assertEqual(code, 0, output)

    def advance(self):
        self.git("commit", "--allow-empty", "-m", "second")


class ReportTest(CodeCase):
    def test_same_head_is_fresh_and_a_moved_head_is_stale(self):
        self.assertFalse(report(self.started, self.root)["stale"])
        self.advance()
        stale = report(self.started, self.root)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["started"], self.started)
        self.assertNotEqual(stale["head"], self.started)

    def test_unknown_start_is_never_stale(self):
        self.assertFalse(report(None, self.root)["stale"])

    def test_git_adapter_failure_leaves_head_unknown(self):
        with mock.patch("fleet.tracking.supervise.code.git", side_effect=RuntimeError("Git adapter failed")):
            self.assertEqual(report(self.started, self.root),
                             {"started": self.started, "head": None, "stale": False})

    def test_loop_notice_is_one_line_only_when_stale(self):
        lines = []
        self.assertFalse(stale_loop_notice(self.root, self.started, lines.append))
        self.advance()
        self.assertTrue(stale_loop_notice(self.root, self.started, lines.append))
        self.assertEqual(len(lines), 1)
        self.assertIn("restart", lines[0])


class StatusTest(CodeCase):
    def tracking(self):
        poller = mock.Mock()
        poller.status.return_value = {}
        return CodeTracking({}, poller, root=self.root, started=self.started, accounts_database=self.accounts.path)

    def test_status_and_loop_say_stale_code(self):
        tracking = self.tracking()
        record_loop_start(self.accounts, self.root, self.started)
        self.assertFalse(tracking.status()["stale_code"])
        self.assertFalse(tracking.check_state("loop")["stale_code"])
        self.advance()
        status = tracking.status()
        self.assertTrue(status["stale_code"])
        self.assertTrue(status["code"]["stale"])
        loop = tracking.check_state("loop")
        self.assertTrue(loop["stale_code"])
        self.assertEqual(loop["code"]["started"], self.started)

    def test_loop_that_never_recorded_its_commit_is_not_called_stale(self):
        self.advance()
        self.assertFalse(self.tracking().check_state("loop")["stale_code"])

    def test_loop_compares_the_head_of_its_own_code_checkout(self):
        loop_root = self.root.with_name("loop-checkout")
        self.init_checkout(loop_root)
        self.git("commit", "--allow-empty", "-m", "loop starts here", root=loop_root)
        loop_started = checkout_head(loop_root)
        record_loop_start(self.accounts, loop_root, loop_started)
        tracking = self.tracking()

        self.assertFalse(tracking.check_state("loop")["stale_code"])
        self.assertEqual(tracking.check_state("loop")["code"]["head"], loop_started)
        self.git("commit", "--allow-empty", "-m", "advance loop checkout", root=loop_root)
        self.assertTrue(tracking.check_state("loop")["stale_code"])
        self.assertFalse(tracking.status()["stale_code"])


class IdleExitTest(CodeCase):
    def test_exits_only_when_launchd_started_stale_and_idle(self):
        flight = InFlight()
        stopped = []
        fresh = exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=True)
        fresh()
        self.advance()
        exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=False)()
        self.assertEqual(stopped, [])
        step = exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=True)
        with flight.request("/api/status"):
            step()
            self.assertEqual(stopped, [])
        with flight.request("/api/events"):
            step()
        self.assertEqual(stopped, [1])

    def test_a_request_in_flight_is_counted_through_the_handler(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        entered, release = Event(), Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                entered.set()
                release.wait(5)
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        flight = InFlight()
        flight.watch(server)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = HTTPConnection("127.0.0.1", server.server_port)
        Thread(target=lambda: (client.request("GET", "/api/status"), client.getresponse().read()), daemon=True).start()
        self.assertTrue(entered.wait(5))
        self.assertFalse(flight.idle)
        release.set()
        for _ in range(100):
            if flight.idle:
                break
            Event().wait(0.05)
        self.assertTrue(flight.idle)

    def test_a_request_held_across_the_stale_decision_completes_and_later_ones_are_refused(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        entered, release = Event(), Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                entered.set()
                release.wait(5)
                body = b"complete"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        flight = InFlight()
        flight.watch(server)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        stopped, results = [], []

        def held():
            client = HTTPConnection("127.0.0.1", server.server_port)
            client.request("GET", "/api/status")
            response = client.getresponse()
            results.append((response.status, response.read()))

        thread = Thread(target=held, daemon=True)
        thread.start()
        self.assertTrue(entered.wait(5))
        self.advance()
        step = exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=True)
        step()
        self.assertEqual(stopped, [])
        release.set()
        thread.join(5)
        self.assertEqual(results, [(200, b"complete")])
        self.assertTrue(flight.drain(5))
        step()
        self.assertEqual(stopped, [1])
        client = HTTPConnection("127.0.0.1", server.server_port)
        client.request("GET", "/api/status")
        refused = client.getresponse()
        self.assertEqual(refused.status, 503)
        self.assertEqual(refused.read(), b'{"error": "restarting"}')
        self.assertTrue(flight.drain(5))
