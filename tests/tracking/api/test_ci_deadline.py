import io
import json
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.request import build_opener

from fleet.tracking.api.ci_errors import BUDGET_SECONDS, ci_errors, cursor
from fleet.tracking.poller import GitHubTransport, Poller
from fleet.tracking.poller.deadline import Deadline, DeadlineReached
from fleet.tracking.poller.transport import chunks

REPO = "team/project"
ROOT = f"/repos/{REPO}"
SHA = "f5fb577a20fc28b225d069ecd0140e7648662950"
CLI_WAIT = 90


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def wait(self, seconds, timeout):
        if seconds > timeout:
            self.now += timeout
            raise TimeoutError("timed out")
        self.now += seconds


class FakeResponse(io.BytesIO):
    def __init__(self, clock, code, body, chunk_delay, timeout):
        super().__init__(body)
        self.code, self.headers, self.clock = code, Message(), clock
        self.chunk_delay, self.timeout = chunk_delay, timeout
        self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=self))

    def fileno(self):
        return 3

    def settimeout(self, seconds):
        self.timeout = seconds

    def read1(self, size=-1):
        self.clock.wait(self.chunk_delay, self.timeout)
        return super().read1(size)


class FakeGitHub:
    def __init__(self, clock):
        self.clock, self.page_delay, self.log_delay = clock, 0, 0
        self.runs = [run(71)]
        self.jobs = {(71, 1): failed(range(100, 103))}
        self.annotation_pages = 1
        self.refuse = set()
        self.log = b"FAIL: case\n"

    def open(self, request, timeout):
        path = request.full_url.removeprefix("https://api.github.com")
        self.clock.wait(self.page_delay, timeout)
        if path.endswith("/logs"):
            return FakeResponse(self.clock, 200, self.log, self.log_delay, timeout)
        code, data = self.route(path)
        return FakeResponse(self.clock, code, json.dumps(data).encode(), 0, timeout)

    def route(self, path):
        path, _, query = path.partition("?")
        page = int(dict(part.split("=") for part in query.split("&")).get("page", 1)) if query else 1
        if path == f"{ROOT}/actions/runs":
            return 200, {"workflow_runs": self.runs[(page - 1) * 100:page * 100]}
        if path.startswith(f"{ROOT}/actions/runs/") and path.count("/") == 6:
            return 200, next(row for row in self.runs if row["id"] == int(path.rsplit("/", 1)[1]))
        if path.endswith("/jobs"):
            parts = path.split("/")
            key = int(parts[6]), int(parts[8])
            if key in self.refuse:
                self.refuse.discard(key)
                return 403, {"message": "refused"}
            return 200, {"jobs": self.jobs[key][(page - 1) * 100:page * 100]}
        if path.endswith("/annotations"):
            warning = {"annotation_level": "warning", "message": "deprecated"}
            failure = {"annotation_level": "failure", "message": f"failed on page {page}", "path": "a.py",
                       "start_line": 1}
            return 200, [failure] if page == self.annotation_pages else [warning] * 100
        raise AssertionError(path)


class FakeLock:
    def __init__(self, clock):
        self.clock = clock

    def acquire(self, timeout):
        self.clock.now += timeout
        return False


def run(number, attempt=1, status="completed", conclusion="failure"):
    return {"id": number, "name": f"run {number}", "head_sha": SHA, "status": status, "conclusion": conclusion,
            "run_attempt": attempt}


def failed(numbers):
    return [{"id": number, "name": f"job {number}", "status": "completed", "conclusion": "failure"}
            for number in numbers]


def slow_pages(github):
    github.page_delay = 4.9
    github.jobs[71, 1] = failed(range(100, 112))


def slow_log(github):
    github.log_delay = 2
    github.log = b"noise line\n" * (400 * 1024) + b"FAIL: late\n"


def lock_held(github):
    github.lock_held = True


def annotations_past_page_ten(github):
    github.annotation_pages = 12


def more_than_100_runs(github):
    github.runs = [run(number, conclusion="success") for number in range(1, 101)] + [run(171)]
    github.jobs = {(171, 1): failed([500])}


def cursor_after_job_list_changes(github):
    github.runs = [run(70, status="in_progress", conclusion=None), run(71)]
    github.jobs = {(71, 1): failed(range(100, 112)), (70, 1): failed([300]), (71, 2): failed([200, 201])}

    def change():
        github.runs = [run(70), run(71, attempt=2)]
    github.between = change


def earlier_run_unread(github):
    github.runs = [run(70), run(71)]
    github.jobs = {(70, 1): failed([300]), (71, 1): failed(range(100, 112))}
    github.refuse = {(70, 1)}


CASES = [
    (slow_pages, [f"job {number}" for number in range(100, 112)], None),
    (slow_log, ["job 100", "job 101", "job 102"], "log read stopped early"),
    (lock_held, [], "time budget reached waiting for another CI read"),
    (annotations_past_page_ten, ["job 100", "job 101", "job 102"], None),
    (more_than_100_runs, ["job 500"], None),
    (cursor_after_job_list_changes, [f"job {number}" for number in [*range(100, 110), 300, 200, 201]], None),
    (earlier_run_unread, [f"job {number}" for number in [*range(100, 110), 300, 110, 111]], "jobs of run 70 unread"),
]


class CIDeadlineTest(TestCase):
    def read_all(self, github, limit=8):
        with patch("fleet.tracking.poller.transport.build_opener", return_value=github):
            transport = GitHubTransport("fixture-token")
        poller = Poller([{"repository": REPO, "board": 1}], transport, clock=lambda: 100)
        if getattr(github, "lock_held", False):
            poller._projects[REPO].ci_lock = FakeLock(github.clock)
        replies, resume = [], None
        for _ in range(limit):
            start = github.clock.now
            reply = ci_errors(poller, REPO, SHA, resume, clock=github.clock)
            replies.append((github.clock.now - start, reply))
            if reply["next"] is None or getattr(github, "lock_held", False):
                break
            if between := getattr(github, "between", None):
                between()
                github.between = None
            resume = cursor(reply["next"])
        return replies

    def test_every_read_returns_within_the_deadline_complete_or_marked_with_a_cursor(self):
        for setup, names, note in CASES:
            with self.subTest(case=setup.__name__):
                github = FakeGitHub(Clock())
                setup(github)

                replies = self.read_all(github)

                for elapsed, reply in replies:
                    self.assertLessEqual(elapsed, BUDGET_SECONDS)
                    self.assertLess(elapsed, CLI_WAIT)
                    if reply["next"] is not None:
                        self.assertTrue(reply["incomplete"])
                self.assertEqual([job["name"] for _, reply in replies for job in reply["jobs"]], names)
                notes = [line for _, reply in replies for line in reply["incomplete"]]
                if note:
                    self.assertTrue(any(note in line for line in notes), notes)
                if setup is not lock_held:
                    self.assertIsNone(replies[-1][1]["next"])
                else:
                    self.assertIsNotNone(replies[-1][1]["next"])

    def test_annotations_past_page_ten_are_read(self):
        github = FakeGitHub(Clock())
        annotations_past_page_ten(github)
        [(_, reply)] = self.read_all(github)
        self.assertEqual(reply["jobs"][0]["errors"][0], "a.py:1: failed on page 12")


class Body(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"FAIL: case\n" * 20000
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class SocketReadTest(TestCase):
    def test_reads_set_the_socket_timeout_from_the_deadline_until_the_body_ends(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Body)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        clock = Clock()
        deadline = Deadline(10, 0, clock)

        with build_opener().open(f"http://127.0.0.1:{server.server_port}/", timeout=5) as response:
            body = b"".join(chunks(response, deadline))
            clock.now = 11
            with self.assertRaises(DeadlineReached):
                next(chunks(response, deadline))

        self.assertEqual(body, b"FAIL: case\n" * 20000)
