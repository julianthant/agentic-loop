import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.request import urlopen

from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.poller import Poller, Response

REPO = "team/project"
OLD = {"number": 81, "node_id": "old", "title": "An old issue", "state": "closed",
       "closed_at": "2026-01-01T00:00:00Z"}


class GitHub:
    def __init__(self):
        self.calls = []

    def rest(self, path, etag):
        self.calls.append((path, etag))
        if path == f"/repos/{REPO}/issues/81":
            return Response(200, {}, OLD)
        raise AssertionError(path)


class IssueLookupTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.github = GitHub()
        poller = Poller([{"repository": REPO}], self.github)
        tracking = Tracking({REPO: Project(Path(folder.name) / "project.sqlite3")}, poller)
        server = make_server(("127.0.0.1", 0), tracking)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_old_issue_by_number_uses_one_budgeted_read_for_repeats(self):
        url = f"{self.url}/api/issue-lookup?repo={REPO}&number=81"
        for _ in range(2):
            with urlopen(url, timeout=2) as response:
                self.assertEqual(json.load(response), {
                    "number": 81, "title": "An old issue", "state": "closed",
                    "closed_at": "2026-01-01T00:00:00Z",
                })
        self.assertEqual(self.github.calls, [(f"/repos/{REPO}/issues/81", None)])
