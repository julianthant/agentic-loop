import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase, mock
from urllib.request import urlopen

from fleet.config.project import ConfigError
from fleet.store import LeaseSession, StoreError, open_project
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.events import Events, Observer
from fleet.tracking.poller import Poller
from tests.tracking.api import test_api
from tests.tracking.poller.test_poller import FakeGitHub

REPO = "team/project"


class EventLogHTTPTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request
    lease_sessions = test_api.TrackingHTTPTest.lease_sessions

    def open_reviewer(self, log):
        _, reviewer = self.lease_sessions()
        return self.request(f"/api/leases?repo={REPO}&number=7", {
            "action": "open", "role": "reviewer", "stage": "Reviewing", "session": reviewer, "log": log})

    def test_a_logged_lease_write_is_paged_and_streamed(self):
        with urlopen(self.url + "/api/events", timeout=2) as stream:
            self.assertEqual(stream.readline(), b"event: reset\n")
            stream.readline(), stream.readline()
            status, _ = self.open_reviewer({"kind": "reviewer_started", "text": "abc1234"})
            self.assertEqual(status, 200)
            while stream.readline() != b"event: event\n":
                pass
            pushed = json.loads(stream.readline().removeprefix(b"data: "))
        status, page = self.request(f"/api/events?repo={REPO}&since=0")
        self.assertEqual(status, 200)
        self.assertEqual(pushed, {"repository": REPO, "data": page[0]})
        self.assertEqual({key: page[0][key] for key in ("repository", "issue", "role", "kind", "route", "account",
                                                        "dispatch", "text")},
                         {"repository": REPO, "issue": 7, "role": "reviewer", "kind": "reviewer_started",
                          "route": "claude/opus/medium", "account": "reviewer-account",
                          "dispatch": "reviewer-dispatch", "text": "abc1234"})
        self.assertEqual(self.request(f"/api/events?repo={REPO}&since={page[0]['id']}&limit=5"), (200, []))
        self.assertEqual(self.request(f"/api/events?repo={REPO}&limit=1")[1], page)

    def test_a_refused_lease_write_logs_nothing(self):
        self.assertEqual(self.open_reviewer({"kind": "reviewer_started", "text": ""})[0], 200)
        _, reviewer = self.lease_sessions()
        late = dict(reviewer, dispatch="late")
        status, _ = self.request(f"/api/leases?repo={REPO}&number=7", {
            "action": "open", "role": "reviewer", "stage": "Reviewing", "session": late,
            "log": {"kind": "reviewer_started", "text": ""}})
        self.assertEqual(status, 409)
        self.assertEqual([row["dispatch"] for row in self.request(f"/api/events?repo={REPO}&since=0")[1]], ["reviewer-dispatch"])

    def test_bad_logs_and_page_queries_are_refused(self):
        self.assertEqual(self.open_reviewer({"kind": "prompted", "text": ""})[0], 400)
        self.assertEqual(self.open_reviewer({"kind": "started"})[0], 400)
        self.assertEqual(self.open_reviewer({"kind": "started", "text": "x" * 201})[0], 400)
        _, reviewer = self.lease_sessions()
        owner = {key: reviewer[key] for key in ("dispatch", "terminal")}
        status, _ = self.request(f"/api/leases?repo={REPO}&number=7", {
            "action": "update", "role": "reviewer", **owner, "log": {"kind": "started", "text": ""}})
        self.assertEqual(status, 400)
        for query in ("since=-1", "since=x", "limit=0", "limit=1001"):
            with self.subTest(query=query):
                self.assertEqual(self.request(f"/api/events?repo={REPO}&{query}")[0], 400)
        self.assertEqual(self.request("/api/events?since=0")[0], 400)
        self.assertEqual(self.request("/api/events?repo=team/unknown&since=0")[0], 404)

    def test_each_project_pages_only_its_own_events(self):
        self.assertEqual(self.open_reviewer({"kind": "reviewer_started", "text": ""})[0], 200)
        self.assertEqual([row["repository"] for row in self.request(f"/api/events?repo={REPO}")[1]], [REPO])
        self.assertEqual(self.request("/api/events?repo=team/other"), (200, []))


class EventIsolationTest(TestCase):
    def test_a_project_recovering_from_an_initial_read_failure_resets_the_stream(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "project.sqlite3"
        broken = b"not a database " * 100
        database.write_bytes(broken)
        tracking = Tracking({REPO: Project(database)}, test_api.FakePoller())
        stream = tracking.events.stream(Event())
        self.assertTrue(next(stream).startswith(b"event: reset\n"))
        database.unlink()
        with open_project(database) as store:
            for issue in (7, 8):
                session = LeaseSession(f"worker-{issue}", f"pane-{issue}", "mac", "", "claude/opus/medium", "normal")
                store.open_lease(issue, "coder", repository=REPO, stage="Coding", log="started", session=session)
                tracking.publish_events()
                if issue == 7:
                    self.assertTrue(next(stream).startswith(b"event: reset\n"))
                    self.assertEqual([row["issue"] for row in tracking.event_page(REPO, 0, 10)], [7])
        self.assertTrue(next(stream).startswith(b"event: event\n"))

    def test_an_unreadable_project_does_not_stop_another_projects_events(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        broken, good = directory / "broken.sqlite3", directory / "good.sqlite3"
        broken.write_bytes(b"not a database " * 100)
        tracking = Tracking({"team/broken": Project(broken), REPO: Project(good)}, test_api.FakePoller())
        with open_project(good) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", log="started",
                             session=LeaseSession("one", "pane-one", "mac", "", "claude/opus/medium", "normal"))
        for _ in range(2):
            tracking.publish_events()
        frames = [json.loads(frame.split(b"data: ", 1)[1]) for _, frame in tracking.events._frames
                  if frame.startswith(b"event: event\n")]
        self.assertEqual([(frame["repository"], frame["data"]["kind"]) for frame in frames], [(REPO, "started")])


class FlakyTracking:
    def __init__(self, failure):
        self.events = Events()
        self.failure = failure
        self.calls = 0

    def publish_events(self):
        pass

    def event_sources(self):
        self.calls += 1
        if self.calls == 1:
            raise self.failure
        return [(("issues", REPO), {"calls": 1})]


class ObserverFailureTest(TestCase):
    def test_a_locked_database_does_not_stop_the_observer_or_hold_its_lock(self):
        for failure in (StoreError("Project database error: database is locked"),
                        ConfigError("config.toml: Expected newline")):
            with self.subTest(failure=type(failure).__name__):
                tracking = FlakyTracking(failure)
                observer = Observer(tracking)
                stream = tracking.events.stream(observer.stop)
                self.assertEqual(next(stream), b"event: reset\ndata: {}\n\n")
                observer.thread.start()
                self.addCleanup(observer.thread.join, 5)
                self.addCleanup(observer.stop.set)
                self.assertTrue(next(stream).startswith(b"event: issues\n"))
                self.assertTrue(observer.thread.is_alive())
                self.assertTrue(tracking.events._condition.acquire(blocking=False))
                tracking.events._condition.release()
                observer.stop.set()
                tracking.events.wake()
                observer.thread.join(5)
                self.assertFalse(observer.thread.is_alive())


class LockedRoundsTest(TestCase):
    def test_a_locked_rounds_read_leaves_the_poller_free_and_publishing_resumes(self):
        repo = "sample/first"
        github = FakeGitHub()
        github.serve("/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc",
                     [{"number": 1, "node_id": "issue-1", "state": "open", "body": "", "updated_at": "now"}], '"one"')
        poller = Poller([{"repository": repo, "board": 2}], github)
        poller.poll(repo)
        self.assertIsNotNone(poller.snapshot(repo)["issues"]["last_good_at"])
        directory = Path(self.enterContext(TemporaryDirectory()))
        tracking = Tracking({repo: Project(directory / "project.sqlite3")}, poller,
                            accounts_database=directory / "accounts.sqlite3")
        rounds, failed = Tracking.rounds, Event()

        def locked_once(self, name):
            if not failed.is_set():
                failed.set()
                raise StoreError("Project database error: database is locked")
            return rounds(self, name)

        observer = Observer(tracking)
        stream = tracking.events.stream(observer.stop)
        self.assertEqual(next(stream), b"event: reset\ndata: {}\n\n")
        published = []

        def read_issues():
            for frame in stream:
                if frame.startswith(b"event: issues\n"):
                    published.append(json.loads(frame.split(b"data: ", 1)[1]))
                    return

        with mock.patch.object(Tracking, "rounds", locked_once):
            observer.thread.start()
            self.addCleanup(observer.thread.join, 5)
            self.addCleanup(tracking.events.wake)
            self.addCleanup(observer.stop.set)
            self.assertTrue(failed.wait(5))
            snapshot = []
            reader = Thread(target=lambda: snapshot.append(poller.snapshot(repo)))
            reader.start()
            reader.join(2)
            self.assertFalse(reader.is_alive())
            self.assertEqual(snapshot[0]["issues"]["data"][1]["number"], 1)
            waiter = Thread(target=read_issues, daemon=True)
            waiter.start()
            waiter.join(5)
            self.assertFalse(waiter.is_alive())
        self.assertTrue(observer.thread.is_alive())
        self.assertEqual([row["number"] for row in published[0]["data"]], [1])
