import json
from unittest import TestCase
from urllib.request import urlopen

from tests.tracking.api import test_api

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
