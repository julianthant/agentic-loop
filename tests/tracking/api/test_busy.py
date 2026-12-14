import json
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from unittest import TestCase, mock

from fleet.store import LeaseSession, open_project
from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.poller import Poller
from fleet.tracking.poller import Sample
from fleet.tracking.supervise.code import CodeTracking
from fleet.tracking.supervise.watchdog import BOUND
from tests.tracking.api.fakes import FakePoller

REPO = "team/project"
TOKEN = "secret"


class HeldTracking(CodeTracking):
    def __init__(self, directory):
        super().__init__({REPO: Project(directory / "project.sqlite3")}, FakePoller(), root=None, started=None)
        self.released = Event()
        self.count_lock = Lock()
        self.entered = 0

    def read(self, route, repo, number):
        if route != "issues":
            return super().read(route, repo, number)
        with self.count_lock:
            self.entered += 1
        self.released.wait(30)
        return []


class ReadingTracking(Tracking):
    def __init__(self, directory):
        database = directory / "project.sqlite3"
        with open_project(database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", log="started",
                             session=LeaseSession("one", "pane-one", "mac", "", "claude/opus/medium", "normal"))
        poller = Poller([{"repository": REPO, "board": 1}], None)
        issues = {number: {"number": number, "node_id": f"I_{number}", "state": "open", "title": f"Issue {number}",
                           "body": "x" * 1500, "labels": [{"name": "bug"}], "updated_at": "2026-12-13T00:00:00Z"}
                  for number in range(1, 4000)}
        pulls = {number: {"number": number, "state": "open", "head": {"ref": f"task/{number}", "sha": "a" * 40},
                          "body": "y" * 500} for number in range(1, 2000)}
        poller._projects[REPO].publish(issues=Sample(issues, time()), pulls=Sample(pulls, time()),
                                       issue_details=Sample({}, time()))
        super().__init__({REPO: Project(database)}, poller)
        self.count_lock = Lock()
        self.active = self.done = 0

    def read(self, route, repo, number):
        if route != "issues":
            return super().read(route, repo, number)
        with self.count_lock:
            self.active += 1
        try:
            return super().read(route, repo, number)
        finally:
            with self.count_lock:
                self.active -= 1
                self.done += 1


class BusyHandlersTest(TestCase):
    def serve(self, tracking):
        server = make_server(("127.0.0.1", 0), tracking, token=TOKEN)
        server.daemon_threads = False
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 30)
        self.addCleanup(server.shutdown)
        if isinstance(tracking, HeldTracking):
            self.addCleanup(tracking.released.set)
        return server.server_port

    def get(self, port, path, timeout=60):
        connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            connection.request("GET", path, headers={"Authorization": f"Bearer {TOKEN}"})
            with connection.getresponse() as response:
                return response.status, response.read()
        except OSError as error:
            return type(error).__name__, b""
        finally:
            connection.close()

    def crowd(self, port, count, until=None):
        def client():
            self.get(port, f"/api/issues?repo={REPO}")
            while until is not None and not until.is_set():
                self.get(port, f"/api/issues?repo={REPO}")

        for _ in range(count):
            Thread(target=client, daemon=True).start()

    def wait_for(self, reached):
        deadline = monotonic() + 30
        while not reached() and monotonic() < deadline:
            sleep(0.01)
        self.assertTrue(reached())

    def test_status_answers_within_the_watchdog_bound_while_a_crowd_of_real_issue_reads_holds_the_interpreter(self):
        tracking = ReadingTracking(Path(self.enterContext(TemporaryDirectory())))
        port = self.serve(tracking)
        stop = Event()
        self.addCleanup(stop.set)
        self.crowd(port, 96, until=stop)
        self.wait_for(lambda: tracking.done >= 20)

        before, answers, reading, worst = tracking.done, [], [], 0
        end = monotonic() + 6
        while monotonic() < end:
            reading.append(tracking.active > 0)
            started = monotonic()
            answers.append(self.get(port, "/api/status", timeout=BOUND)[0])
            worst = max(worst, monotonic() - started)

        self.assertTrue(answers)
        self.assertEqual(set(answers), {200})
        self.assertLess(worst, BOUND)
        self.assertGreater(tracking.done, before)
        self.assertGreaterEqual(sum(reading), len(reading) / 2)

    def test_numbered_read_deadline_includes_waiting_for_a_handler(self):
        tracking = HeldTracking(Path(self.enterContext(TemporaryDirectory())))
        with mock.patch("fleet.tracking.api.http.HANDLERS", 1):
            port = self.serve(tracking)
        self.crowd(port, 1)
        self.wait_for(lambda: tracking.entered == 1)
        with mock.patch("fleet.tracking.poller.ISSUE_READ_SECONDS", 0.2):
            for suffix in ("", "&fresh=1"):
                status, body = self.get(port, f"/api/issues?repo={REPO}&number=7{suffix}", timeout=2)
                self.assertEqual(status, 504)
                self.assertIn("waiting for a handler", json.loads(body)["error"])

    def test_a_request_queued_past_the_handler_timeout_is_refused_while_status_and_events_answer(self):
        with (mock.patch("fleet.tracking.api.http.HANDLERS", 2),
              mock.patch("fleet.tracking.api.http.QUEUE_SECONDS", 0.2)):
            tracking = HeldTracking(Path(self.enterContext(TemporaryDirectory())))
            port = self.serve(tracking)
        self.crowd(port, 2)
        self.wait_for(lambda: tracking.entered == 2)

        status, body = self.get(port, f"/api/issues?repo={REPO}", timeout=5)
        self.assertEqual((status, json.loads(body)), (503, {"error": "Tracking is busy"}))
        self.assertEqual(tracking.entered, 2)
        self.assertEqual(self.get(port, "/api/status", timeout=5)[0], 200)

        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/events", headers={"Authorization": f"Bearer {TOKEN}"})
        stream = connection.getresponse()
        self.assertEqual(stream.status, 200)
        self.assertEqual(stream.read1(65536), b"event: reset\ndata: {}\n\n")

    def test_a_burst_of_connections_fits_the_listen_backlog(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        server = make_server(("127.0.0.1", 0), HeldTracking(directory), token=TOKEN)
        self.addCleanup(server.server_close)
        self.assertGreaterEqual(server.request_queue_size, 128)


class StatusCopiesTest(TestCase):
    def test_numbered_snapshot_skips_unrelated_issues_and_run_history(self):
        poller = Poller([{"repository": REPO, "board": 1}], None, clock=lambda: 100)
        poller._projects[REPO].publish(issues=Sample({7: {"number": 7}, 8: {"number": 8}}, 90),
                                       issue_details=Sample({7: {}, 8: {}}, 90),
                                       runs=Sample({1: {}}, 90))
        sources, _, _ = poller.issue_snapshot(REPO, 7)
        self.assertEqual(sources["issues"]["data"], {7: {"number": 7}})
        self.assertEqual(sources["issue_details"]["data"], {7: {}})
        self.assertNotIn("runs", sources)

    def test_status_reports_every_source_without_copying_its_data(self):
        poller = Poller([{"repository": REPO, "board": 1}], None, clock=lambda: 100)
        rows = {number: {"number": number, "body": "x" * 100} for number in range(1, 200)}
        poller._projects[REPO].publish(issues=Sample(rows, 90), pulls=Sample({}, 95, "HTTPError"))
        directory = Path(self.enterContext(TemporaryDirectory()))
        tracking = Tracking({REPO: Project(directory / "project.sqlite3")}, poller)

        with mock.patch("fleet.tracking.poller.project.deepcopy", side_effect=AssertionError("copied poller data")):
            status = tracking.status()

        sources = status["sources"][REPO]
        self.assertEqual(sources["issues"], {"last_good_at": 90, "age_seconds": 10, "stale": False, "error": None})
        self.assertEqual(sources["pulls"], {"last_good_at": 95, "age_seconds": 5, "stale": False, "error": "HTTPError"})
        self.assertEqual(sources["runs"], {"last_good_at": None, "age_seconds": None, "stale": True, "error": None})
        self.assertEqual(poller.snapshot(REPO)["issues"]["data"], rows)
