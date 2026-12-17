import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket
from fleet.tracking.api import Project, Tracking, make_server
from tests.test_ticket_plan import REPO, feature, issue, link

from .fakes import FakePoller


class ExecutionTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        poller = FakePoller()
        self.sources = poller.snapshot(REPO)
        self.rows = {row["number"]: row for row in [
            feature(), issue(11, "[DB] Add field"), issue(12, "[Auth] Send mail"),
            issue(13, "[Auth] Verify mail", blocked_by=[link(12)])]}
        self.sources["issues"]["data"] = self.rows
        self.sources["issue_details"]["data"] = {
            n: {"cards": [{"id": str(n), "status": {"name": "Todo"}}]} for n in self.rows}
        poller.snapshot = lambda repo: self.sources
        self.tracking = Tracking({REPO: Project(root / "project.sqlite3")}, poller)
        self.serve()

    def serve(self, *, roadmap_only=False):
        server = self.enterContext(make_server(("127.0.0.1", 0), self.tracking, roadmap_only=roadmap_only))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/api/execution?repo={REPO}"

    def request(self, view=None, status=200, **change):
        body = None if view is None else json.dumps({"revision": view["revision"], **change}).encode()
        try:
            response = urlopen(Request(self.url, body, {"Content-Type": "application/json"}), timeout=5)
        except HTTPError as error:
            response = error
        with response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def starts(self):
        rows = self.tracking.read("issues", REPO, None)["data"]
        return [action.issue for action in decide([read_ticket(row)[0] for row in rows], [], 0)]

    def test_roadmap_only_allows_settings_but_refuses_start_and_loop_writes(self):
        self.serve(roadmap_only=True)
        view = self.request()
        self.assertTrue(view["roadmap_only"])
        selected = self.request(view, scope="ticket", number=11, selected=True)
        self.assertTrue(selected["tickets"]["11"]["selected"])
        self.request(selected, 403, mode="running")
        self.assertEqual(self.request()["mode"], "paused")
        self.url = self.url.split("/execution")[0] + "/loop/check"
        self.request(selected, 403)

    def test_selection_priority_and_modes_control_dispatch_without_local_credentials(self):
        initial = self.request()
        self.assertTrue(initial["writable"])
        self.assertFalse(initial["operator_required"])
        self.assertEqual(initial["mode"], "paused")
        self.assertFalse(any(t["selected"] for t in initial["tickets"].values()))
        view = self.request(initial, scope="milestone", number=1, selected=True)
        self.assertEqual(self.starts(), [])
        view = self.request(view, mode="running")
        self.assertEqual(self.starts(), [12, 11])
        self.assertIsNone(view["tickets"]["13"]["rank"])
        view = self.request(view, scope="ticket", number=11, priority=9)
        self.assertEqual(self.starts(), [11, 12])
        self.request(initial, 409, mode="paused")
        self.request(view, 400, scope="ticket", number=12, priority=True)
        self.request(view, 400, scope="ticket", number=12, priority=10)
        self.assertEqual(self.request(), view)
        view = self.request(view, scope="feature", number=10, selected=False)
        self.assertEqual(self.starts(), [])
        view = self.request(view, scope="ticket", number=11, selected=True)
        self.assertEqual(self.starts(), [11])
        self.request(view, mode="paused")
        self.assertEqual(self.starts(), [])

    def test_changed_members_and_stale_github_data_require_new_approval(self):
        view = self.request(self.request(), scope="feature", number=10, selected=True)
        for n in (11, 12):
            self.rows[n]["labels"] = [{"name": "fleet:batch:mail"}]
        self.request(view, 409, mode="running")
        current = self.request()
        self.assertNotIn("12", current["tickets"])
        self.assertFalse(current["tickets"]["11"]["selected"])
        self.sources["issue_details"]["stale"] = True
        stale = self.request()
        self.request(stale, 409, mode="running")
        self.assertEqual(self.request(stale, mode="stopped")["mode"], "stopped")
