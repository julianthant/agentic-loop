import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import time
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey
from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.test_api import FakePoller


class TestSlotsHTTPTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        projects = {repo: Project(self.root / f"{repo.split('/')[-1]}.sqlite3")
                    for repo in ("team/first", "team/second")}
        self.tracking = Tracking(projects, FakePoller(), accounts_database=self.root / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), self.tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/api"

    def lease(self, repo, issue, *, role="coder"):
        identity = f"{repo}-{role}-{issue}"
        owner = {"dispatch": identity, "terminal": f"pane-{identity}"}
        session = LeaseSession(**owner, host="mac", account="acct", route="agent/model/effort", tier="normal")
        with open_project(self.tracking.projects[repo].database) as store:
            store.open_lease(issue, role, repository=repo, stage="Coding", session=session)
        return owner

    def request(self, route, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = Request(f"{self.base}/{route}", data=data, headers={"Content-Type": "application/json"})
        try:
            response = urlopen(req, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def slot(self, repo, issue, owner, action="take"):
        return self.request(f"test-slots?repo={repo}&number={issue}", owner | {"action": action})

    def test_legacy_route_reports_zero_capacity_and_never_grants_a_slot(self):
        owner = self.lease("team/first", 7)
        self.assertEqual(self.slot("team/first", 7, owner), (200, {"granted": False, "holders": []}))
        for _ in range(2):
            self.assertEqual(self.slot("team/first", 7, owner, "release"), (200, {"granted": True, "holders": []}))
        self.assertEqual(self.request("test-slots"), (200, {"capacity": 0, "holders": []}))

    def test_legacy_database_holders_are_hidden(self):
        repo = "team/first"
        self.lease(repo, 7)
        with open_project(self.tracking.projects[repo].database) as store, store._connection as connection:
            connection.execute("CREATE TABLE test_slots (issue INTEGER PRIMARY KEY, taken_at REAL NOT NULL)")
            connection.execute("INSERT INTO test_slots VALUES (7, ?)", (time(),))
        self.assertEqual(self.request("test-slots"), (200, {"capacity": 0, "holders": []}))

    def test_legacy_writes_still_require_the_coders_session(self):
        self.lease("team/first", 7)
        reviewer = self.lease("team/first", 7, role="reviewer")
        self.assertEqual(self.slot("team/first", 7, reviewer)[0], 409)
        self.assertEqual(self.slot("team/first", 8, reviewer)[0], 404)
        self.assertEqual(self.slot("team/first", 7, reviewer, action="reset")[0], 400)

    def test_account_view_omits_stale_wsl_accounts(self):
        accounts = {AccountKey(host, "agent", "acct"): None for host in ("mac", "wsl")}
        self.tracking.accounts.record_pass(accounts, now=time())
        self.assertEqual([row["key"]["host"] for row in self.request("accounts")[1]["usage"]], ["mac"])
