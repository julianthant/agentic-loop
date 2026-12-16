import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

from fleet.store import LeaseSession, open_project
from fleet.store.outcomes import record_closes
from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.test_api import FakePoller

REPO = "team/project"
EXAMPLE = (Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml").read_text()


class OutcomesHTTPTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "fleet.toml").write_text(EXAMPLE)
        (root / "roadmap").mkdir()
        self.database = root / "roadmap" / "project.sqlite3"
        self.enterContext(patch("fleet.config.machine.config_dir", return_value=root))
        tracking = Tracking({REPO: Project(self.database)}, FakePoller(), accounts_database=root / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/api/outcomes?repo={REPO}"
        session = LeaseSession("ctx_7", "pane-7", "mac", "", "agent/model/effort", "normal")
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", session=session)
            record_closes(store, REPO, [(7, "backend", "tdd", True)])

    def get(self, query=""):
        try:
            response = urlopen(self.base + query, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_closed_outcomes_are_served_for_the_repository(self):
        status, body = self.get()

        self.assertEqual(status, 200)
        [found] = body["outcomes"]
        self.assertEqual((found["issue"], found["tier"], found["kind"], found["skills"], found["route"], found["merged"]),
                         (7, "normal", "backend", "tdd", "agent/model/effort", True))

    def test_since_limits_the_window_and_must_be_a_whole_number(self):
        closed_at = self.get()[1]["outcomes"][0]["closed_at"]

        self.assertEqual(self.get(f"&since={int(closed_at) + 2}"), (200, {"outcomes": []}))
        self.assertEqual(len(self.get("&since=0")[1]["outcomes"]), 1)
        self.assertEqual(self.get("&since=soon")[0], 400)
        self.assertEqual(self.get("&number=7")[0], 400)
