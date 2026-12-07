import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.poller import Poller, Response

REPO = "team/project"
OLD = {"number": 81, "node_id": "old", "title": "An old issue", "state": "closed",
       "closed_at": "2026-01-01T00:00:00Z"}
PREFIX = "tracking / old:"
EARLIER = OLD | {"number": 20, "title": f"{PREFIX} Ω & details"}
OPEN = {"number": 201, "title": f"{PREFIX} later", "state": "open"}


class GitHub:
    def __init__(self):
        self.calls = []
        self.page_two_status = 200

    def rest(self, path, etag, deadline=None):
        self.calls.append((path, etag))
        if path == f"/repos/{REPO}/issues/81":
            return Response(200, {}, OLD)
        if path == f"/repos/{REPO}/issues?per_page=100&page=1&state=all&sort=created&direction=asc":
            return Response(200, {}, [EARLIER, *[
                {"number": number, "title": "Other ticket", "state": "closed"}
                for number in range(21, 120)
            ]])
        if path == f"/repos/{REPO}/issues?per_page=100&page=2&state=all&sort=created&direction=asc":
            return Response(self.page_two_status, {}, [OPEN, EARLIER | {"number": 202, "pull_request": {}}])
        raise AssertionError(path)


class IssueLookupTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.github = GitHub()
        self.poller = Poller([{"repository": REPO, "board": 1}], self.github, hourly_limits={"rest": 3})
        tracking = Tracking({REPO: Project(Path(folder.name) / "project.sqlite3")}, self.poller)
        server = make_server(("127.0.0.1", 0), tracking)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def lookup(self, **query):
        url = f"{self.url}/api/issue-lookup?{urlencode(dict(repo=REPO, **query))}"
        with urlopen(url, timeout=2) as response:
            return json.load(response)

    def test_old_issue_by_number_uses_one_budgeted_read_for_repeats(self):
        for _ in range(2):
            self.assertEqual(self.lookup(number=81), {
                "number": 81, "title": "An old issue", "state": "closed",
                "closed_at": "2026-01-01T00:00:00Z",
            })
        self.assertEqual(self.github.calls, [(f"/repos/{REPO}/issues/81", None)])
        self.assertEqual(self.poller.status()["rest"]["counted_last_hour"], 1)

    def test_exact_title_and_prefix_share_the_complete_cached_history(self):
        exact = {"number": 20, "title": f"{PREFIX} Ω & details", "state": "closed",
                 "closed_at": "2026-01-01T00:00:00Z"}
        self.assertEqual(self.lookup(title=f"{PREFIX} Ω & details"), exact)
        self.assertEqual(self.lookup(prefix=PREFIX), [exact, OPEN | {"closed_at": None}])
        self.assertEqual(self.lookup(number=20), exact)
        with self.assertRaises(HTTPError) as missing:
            self.lookup(title=PREFIX)
        self.assertEqual(missing.exception.code, 404)
        with self.assertRaises(HTTPError) as ambiguous:
            self.lookup(title="Other ticket")
        self.assertEqual(ambiguous.exception.code, 409)
        self.assertEqual(len(self.github.calls), 2)

    def test_incomplete_history_is_unavailable_within_or_after_budget_exhaustion(self):
        self.github.page_two_status = 503
        with self.assertRaises(HTTPError) as error:
            self.lookup(prefix=PREFIX)
        self.assertEqual(error.exception.code, 503)
        self.github.page_two_status = 200
        with self.assertRaises(HTTPError) as error:
            self.lookup(prefix=PREFIX)
        self.assertEqual(error.exception.code, 503)
        self.assertEqual(len(self.github.calls), 3)

    def test_invalid_selector_does_not_use_github(self):
        for selector in ({}, {"number": 81, "title": "x"}, {"title": " "}, {"number": "bad"}):
            with self.subTest(selector=selector), self.assertRaises(HTTPError) as error:
                self.lookup(**selector)
            self.assertEqual(error.exception.code, 400)
        self.assertEqual(self.github.calls, [])
