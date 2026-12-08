import contextlib
import io
import json
import tempfile
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from queue import Queue
from threading import Event, Thread, current_thread
from http.client import HTTPConnection
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.cli.serve import serve
from fleet.github.checkout import git
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.tracking.api import Project, make_server
from fleet.tracking.api.http import write_lease as real_write
from fleet.tracking.supervise.code import (
    CodeTracking, InFlight, checkout_head, exit_when_stale, record_loop_start, record_restart, report, restart_record,
    retry_delay, stale_loop_notice,
)
from tests.tracking.api.test_api import FakePoller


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
        fresh = exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=True, accounts=self.accounts)
        fresh()
        self.advance()
        exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=False, accounts=self.accounts)()
        self.assertEqual(stopped, [])
        step = exit_when_stale(self.root, self.started, flight, lambda: stopped.append(1), launchd=True, accounts=self.accounts)
        with flight.request("/api/status"):
            step()
            self.assertEqual(stopped, [])
        with flight.request("/api/events"):
            step()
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

    def test_lease_post_admitted_during_head_lookup_completes_before_stale_exit(self):
        repo = "team/project"
        tracking = CodeTracking({repo: Project(self.root / "project.sqlite3")}, FakePoller(),
                                root=self.root, started=self.started)
        flight = InFlight()
        lookup, finish_lookup = Event(), Event()
        entered, release = Event(), Event()
        closing_admission, finish_shutdown = Event(), Event()
        executor = self.enterContext(ThreadPoolExecutor(max_workers=3))
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking))
        flight.watch(server)
        serving = executor.submit(server.serve_forever, poll_interval=0.01)

        checking = []

        def read_head(root):
            if checking and current_thread() is checking[0] and not lookup.is_set():
                lookup.set()
                finish_lookup.wait(5)
            return checkout_head(root)

        def write_lease(*args):
            entered.set()
            release.wait(5)
            return real_write(*args)

        def stop():
            closing_admission.set()
            finish_shutdown.wait(5)
            server.shutdown()

        def request(method, path, body=None):
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                client.request(method, path, body, {"Content-Type": "application/json"})
                with client.getresponse() as response:
                    return response.status, json.load(response)

        self.advance()
        session = {"dispatch": "ctx_coder", "terminal": "coder-pane", "host": "mac", "account": "fixture-seat",
                   "route": "codex/sol/medium", "tier": "normal"}
        post = json.dumps({"action": "open", "role": "coder", "stage": "Coding", "session": session})
        step = exit_when_stale(self.root, self.started, flight, stop, launchd=True, accounts=self.accounts)

        def check_stale():
            checking.append(current_thread())
            step()

        try:
            with (mock.patch("fleet.tracking.supervise.code.checkout_head", side_effect=read_head),
                  mock.patch("fleet.tracking.api.http.write_lease", side_effect=write_lease)):
                stale_check = executor.submit(check_stale)
                self.assertTrue(lookup.wait(5))
                posted = executor.submit(request, "POST", f"/api/leases?repo={repo}&number=7", post)
                self.assertTrue(entered.wait(5))
                finish_lookup.set()
                stale_check.result(timeout=5)
                self.assertFalse(closing_admission.is_set())
                self.assertFalse(serving.done())
                target = checkout_head(self.root)
                self.assertIsNone(restart_record(self.accounts, target))
                release.set()
                status, body = posted.result(timeout=5)
                self.assertEqual(status, 200)
                self.assertEqual((body["issue"], body["stage"], body["session"]), (7, "Coding", session))
                self.assertTrue(flight.drain(5))
                [lease] = tracking.leases(repo)
                self.assertEqual(body, lease | {"age_seconds": mock.ANY})

                shutdown = executor.submit(step)
                self.assertTrue(closing_admission.wait(5))
                self.assertEqual(restart_record(self.accounts, target)["outcome"], "exiting")
                self.assertEqual(request("GET", "/api/status"), (503, {"error": "restarting"}))
                finish_shutdown.set()
                shutdown.result(timeout=5)
                serving.result(timeout=5)
        finally:
            finish_lookup.set()
            release.set()
            finish_shutdown.set()
            server.shutdown()

    def test_stream_spellings_and_finite_event_requests(self):
        flight = InFlight()
        for path in ("/api/events", "/api/events?"):
            with self.subTest(path=path), flight.request(path):
                self.assertTrue(flight.idle)
        for path, method in (("/api/events?repo=team/project", "GET"), ("/api/events?", "POST")):
            with self.subTest(path=path, method=method), flight.request(path, method=method):
                self.assertFalse(flight.idle)


class FailedRestartTest(CodeCase):
    def test_failed_replacement_serves_status_and_skips_repeated_start_for_that_sha(self):
        self.advance()
        target = checkout_head(self.root)
        stop = mock.Mock()
        exit_when_stale(self.root, self.started, InFlight(), stop, launchd=True, accounts=self.accounts)()
        stop.assert_called_once_with()
        stop.reset_mock()
        exit_when_stale(self.root, self.started, InFlight(), stop, launchd=True, accounts=self.accounts)()
        stop.assert_not_called()

        args = Namespace(roots=[self.root], bind="127.0.0.1", port=0, host_name=[])
        servers = Queue()

        def capture(*args, **kwargs):
            server = make_server(*args, **kwargs)
            servers.put(server)
            return server

        with (mock.patch.dict("os.environ", {"FLEET_API_TOKEN": "fixture", "GH_TOKEN": "fixture"}),
              mock.patch("fleet.cli.serve.config_dir", return_value=self.accounts.path.parent),
              mock.patch("fleet.cli.serve.CODE_ROOT", self.root),
              mock.patch("fleet.cli.serve.started_by_launchd", return_value=True),
              mock.patch("fleet.cli.serve.make_server", side_effect=capture),
              mock.patch("fleet.cli.serve.projects_at", side_effect=ImportError("Startup fault")) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            for _ in range(2):
                worker = executor.submit(serve, args)
                server = servers.get(timeout=5)
                try:
                    url = f"http://127.0.0.1:{server.server_port}"
                    status = Request(url + "/api/status", headers={"Authorization": "Bearer fixture"})
                    with urlopen(status, timeout=5) as response:
                        body = json.load(response)
                    self.assertEqual(body["restart"]["target"], target)
                    self.assertEqual(body["restart"]["outcome"], "failed")
                    self.assertTrue(body["restart"]["error"])
                    self.assertFalse(worker.done())
                    with self.assertRaises(HTTPError) as denied:
                        urlopen(url + "/api/status", timeout=5)
                    self.assertEqual(denied.exception.code, 401)
                    denied.exception.close()
                    with self.assertRaises(HTTPError) as unavailable:
                        urlopen(Request(url + "/api/projects", headers={"Authorization": "Bearer fixture"}), timeout=5)
                    self.assertEqual(unavailable.exception.code, 503)
                    unavailable.exception.close()
                finally:
                    server.shutdown()
                self.assertEqual(worker.result(timeout=5), 0)
            setup.assert_called_once_with(args.roots)


class RetriedRestartTest(CodeCase):
    def setUp(self):
        super().setUp()
        record_restart(self.accounts, self.started, "exiting")
        self.args = Namespace(roots=[self.root], bind="127.0.0.1", port=0, host_name=[])
        self.orca = mock.Mock()
        self.orca.call.return_value = {"terminals": [{"title": "orchestrator", "handle": "orchestrator-pane"}]}
        for target, value in (("fleet.cli.serve.config_dir", mock.Mock(return_value=self.accounts.path.parent)),
                              ("fleet.cli.serve.CODE_ROOT", self.root),
                              ("fleet.cli.serve.started_by_launchd", mock.Mock(return_value=True)),
                              ("fleet.cli.serve.Orca", mock.Mock(return_value=self.orca)),
                              ("fleet.cli.serve.INTERVAL", 0.01),
                              ("fleet.tracking.supervise.code.RETRY_FIRST", 0)):
            self.enterContext(mock.patch(target, value))
        self.enterContext(mock.patch.dict("os.environ", {"GH_TOKEN": "fixture"}))

    def fail(self, error, *, reached=True):
        with (mock.patch("fleet.cli.serve.projects_at", side_effect=error) as setup,
              ThreadPoolExecutor(max_workers=1) as executor):
            self.assertEqual(executor.submit(serve, self.args).result(timeout=5), 0)
        self.assertEqual(setup.call_count, int(reached))
        return restart_record(self.accounts, self.started)

    def test_transient_failures_exit_for_another_attempt_and_keep_count_and_error(self):
        locked = AccountsStoreError("Could not access the account store")
        locked.__cause__ = RuntimeError("database is locked")
        for attempt, (error, shown) in enumerate((
                (OSError("network is unreachable"), "network is unreachable"),
                (locked, "database is locked"),
                (ValueError("Startup fault"), "Startup fault")), start=1):
            record = self.fail(error)
            self.assertEqual((record["outcome"], record["attempts"]), ("retrying", attempt))
            self.assertIn(shown, record["error"])

    def test_missing_token_names_the_cause(self):
        with mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": "",
                                            "FLEET_TOKEN_ERROR": "keyring timed out"}):
            record = self.fail(AssertionError("projects are not reached"), reached=False)
        self.assertEqual(record["outcome"], "retrying")
        self.assertIn("keyring timed out", record["error"])

    def test_orchestrator_is_woken_once_after_three_failed_retries(self):
        for _ in range(3):
            self.fail(OSError("offline"))
        self.orca.send_text.assert_not_called()
        for _ in range(2):
            self.fail(OSError("offline"))
        self.orca.send_text.assert_called_once()
        terminal, message = self.orca.send_text.call_args.args
        self.assertEqual(terminal, "orchestrator-pane")
        self.assertIn("offline", message)

    def test_a_start_that_died_midway_is_retried(self):
        record_restart(self.accounts, self.started, "starting")
        with ThreadPoolExecutor(max_workers=1) as executor:
            self.assertEqual(executor.submit(serve, self.args).result(timeout=5), 0)
        self.assertEqual(restart_record(self.accounts, self.started)["outcome"], "retrying")

    def test_bind_failure_is_not_retried(self):
        with (mock.patch("fleet.cli.serve.projects_at", return_value=({}, [])),
              mock.patch("fleet.cli.serve.load_machine"),
              mock.patch("fleet.cli.serve.make_server", side_effect=OSError("address in use")),
              contextlib.redirect_stderr(io.StringIO())):
            with self.assertRaises(OSError):
                serve(self.args)
        self.assertEqual(restart_record(self.accounts, self.started)["outcome"], "failed")

    def test_delay_starts_at_thirty_seconds_doubles_and_stops_at_ten_minutes(self):
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30):
            self.assertEqual([retry_delay(n) for n in range(1, 8)], [30, 60, 120, 240, 480, 600, 600])
