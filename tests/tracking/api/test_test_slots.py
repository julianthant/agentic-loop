import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from time import time
from unittest import TestCase
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.loop.decide import DEAD_AGE
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey
from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.test_api import FakePoller


class TestSlotsHTTPTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        projects = {repo: Project(self.root / f"{repo.split('/')[-1]}.sqlite3")
                    for repo in ("team/first", "team/second")}
        self.tracking = Tracking(projects, FakePoller(), test_slot_cap=2, accounts_database=self.root / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), self.tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/api"

    def lease(self, repo, issue, *, age=0, role="coder"):
        identity = f"{repo}-{role}-{issue}"
        owner = {"dispatch": identity, "terminal": f"pane-{identity}"}
        session = LeaseSession(**owner, host="mac", account="acct", route="agent/model/effort", tier="normal")
        with open_project(self.tracking.projects[repo].database, clock=lambda: time() - age) as store:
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

    def test_cap_is_shared_across_projects_and_concurrent_requests(self):
        tickets = [("team/first", 7), ("team/second", 7), ("team/second", 8)]
        owners = {ticket: self.lease(*ticket) for ticket in tickets}
        ready = Barrier(3)

        def take(ticket):
            ready.wait(timeout=5)
            return self.slot(*ticket, owners[ticket])

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(take, tickets))

        self.assertEqual([status for status, _ in results], [200, 200, 200])
        self.assertCountEqual([result["granted"] for _, result in results], [True, True, False])
        holder = next(ticket for ticket, (_, result) in zip(tickets, results) if result["granted"])
        waiting = next(ticket for ticket, (_, result) in zip(tickets, results) if not result["granted"])
        waiting_result = next(result for _, result in results if not result["granted"])
        self.assertEqual(len(waiting_result["holders"]), 2)
        self.assertEqual(self.request("test-slots")[1], {"capacity": 2, "holders": waiting_result["holders"]})
        self.assertTrue(self.slot(*holder, owners[holder])[1]["granted"])
        self.assertEqual(self.request("test-slots")[1]["holders"], waiting_result["holders"])

        self.assertEqual(self.slot(*holder, owners[waiting], "release")[0], 409)
        self.assertEqual(self.slot(*holder, owners[holder], "release")[0], 200)
        self.assertEqual(self.slot(*holder, owners[holder], "release")[0], 200)
        self.assertTrue(self.slot(*waiting, owners[waiting])[1]["granted"])

    def test_zero_cap_and_reviewer_rejection(self):
        self.tracking.test_slot_cap = 0
        owner = self.lease("team/first", 7)
        reviewer = self.lease("team/first", 7, role="reviewer")
        self.assertEqual(self.slot("team/first", 7, owner), (200, {"granted": False, "holders": []}))
        self.assertEqual(self.slot("team/first", 7, reviewer)[0], 409)

    def test_finishing_or_replacing_a_lease_releases_its_slot(self):
        repo, issue = "team/first", 7
        owner = self.lease(repo, issue)
        successor = {"dispatch": "successor", "terminal": "other-pane"}
        session = dict(**successor, host="mac", account="acct", route="agent/model/effort", tier="normal")
        lease_url = f"leases?repo={repo}&number={issue}"
        self.assertTrue(self.slot(repo, issue, owner)[1]["granted"])
        self.assertEqual(self.request(lease_url, {"role": "coder", "action": "replace", "session": session, **owner})[0], 200)
        self.assertEqual(self.request("test-slots")[1]["holders"], [])
        self.assertTrue(self.slot(repo, issue, successor)[1]["granted"])
        self.assertEqual(self.request(lease_url, {"role": "coder", "action": "delete", **successor})[0], 200)
        self.assertEqual(self.request("test-slots")[1]["holders"], [])

    def test_expired_coder_cannot_take_a_slot(self):
        owner = self.lease("team/first", 7, age=DEAD_AGE)
        self.assertEqual(self.slot("team/first", 7, owner)[0], 409)

    def test_account_view_omits_stale_wsl_accounts(self):
        accounts = {AccountKey(host, "agent", "acct"): None for host in ("mac", "wsl")}
        self.tracking.accounts.record_pass(accounts, now=time())
        self.assertEqual([row["key"]["host"] for row in self.request("accounts")[1]["usage"]], ["mac"])
