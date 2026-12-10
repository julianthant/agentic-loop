import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.store import LeaseSession, custody, open_project
from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.test_api import FakePoller

EXAMPLE = (Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml").read_text()


class CustodyPoller(FakePoller):
    def issue(self, repository, number):
        return self.issues[number], {"cards": [{"id": f"card-{number}", "stage": {"name": self.stage}}]}


class CustodyHTTPTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "fleet.toml").write_text(EXAMPLE + '\n[custody.window]\nhost = "laptop"\n')
        (root / "roadmap").mkdir()
        self.database = root / "roadmap" / "project.sqlite3"
        self.poller = CustodyPoller()
        self.poller.issues = {issue: {"number": issue, "state": "open", "type": {"name": "Task"}}
                              for issue in (7, 8)}
        self.enterContext(patch("fleet.config.machine.config_dir", return_value=root))
        self.tracking = Tracking({"team/project": Project(self.database)}, self.poller,
                                 accounts_database=root / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), self.tracking))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}/api/custody?repo=team/project"
        self.owners = {issue: self.lease(issue) for issue in (7, 8)}

    def lease(self, issue):
        owner = {"dispatch": f"ctx_{issue}", "terminal": f"pane-{issue}"}
        session = LeaseSession(**owner, host="mac", account="", route="agent/model/effort", tier="normal")
        with open_project(self.database) as store:
            store.open_lease(issue, "coder", repository="team/project", stage="Coding", session=session)
        return owner

    def request(self, issue=None, action="take", resource="window"):
        data = None if issue is None else json.dumps(
            self.owners[issue] | {"action": action, "resource": resource}).encode()
        url = self.base if issue is None else f"{self.base}&number={issue}"
        try:
            response = urlopen(Request(url, data=data, headers={"Content-Type": "application/json"}), timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_listing_follows_takes_and_releases(self):
        self.assertTrue(self.request(7)[1]["granted"])
        self.assertEqual(self.request(8), (200, {"granted": False, "holder": 7, "position": 1}))
        (listed,) = self.request()[1]["resources"]
        self.assertEqual((listed["resource"], listed["host"], listed["holder"]["issue"]), ("window", "laptop", 7))
        self.assertEqual([row["issue"] for row in listed["queue"]], [8])
        self.assertIsInstance(listed["holder"]["since"], float)
        self.assertEqual(self.request(8, "release")[0], 409)
        self.assertEqual(self.request(7, "release")[0], 200)
        self.assertEqual(self.request(7, "release")[0], 200)
        (listed,) = self.request()[1]["resources"]
        self.assertEqual((listed["holder"]["issue"], listed["queue"]), (8, []))

    def test_release_during_a_requested_check_leaves_another_pending(self):
        self.request(7)
        in_flight = self.tracking.accounts.request_check("loop")["request_id"]
        self.request(7, "release")
        self.tracking.accounts.record_check("loop", {"checked_at": 1.0, "request_id": in_flight})
        self.assertTrue(self.tracking.accounts.check_state("loop")["pending"])

    def test_unknown_resource_is_refused(self):
        status, body = self.request(7, resource="other")
        self.assertEqual(status, 404)
        self.assertIn("window", body["error"])

    def promote(self):
        self.assertTrue(self.request(7)[1]["granted"])
        self.assertFalse(self.request(8)[1]["granted"])
        self.assertEqual(self.request(7, "release")[0], 200)

    def assert_take_refused_with_pending_grant(self):
        self.assertEqual(self.request(8)[0], 409)
        with open_project(self.database) as store:
            self.assertEqual([(row["issue"], row["state"]) for row in custody.waiting(store)], [(8, "held")])

    def test_paused_loop_refuses_confirmation_without_consuming_the_grant(self):
        self.promote()
        self.tracking.accounts.record_check("loop", {"checked_at": 1.0, "paused": True})
        self.assert_take_refused_with_pending_grant()
        self.tracking.accounts.record_check("loop", {"checked_at": 2.0, "paused": False})
        self.assertTrue(self.request(8)[1]["granted"])

    def test_configured_pause_refuses_confirmation_before_the_next_loop_check(self):
        self.promote()
        (self.database.parent.parent / "config.toml").write_text("[loop]\npaused = true\n")
        self.assert_take_refused_with_pending_grant()

    def test_closed_ticket_cannot_confirm_its_pending_grant(self):
        self.promote()
        self.poller.issues[8]["state"] = "closed"
        self.assert_take_refused_with_pending_grant()

    def test_held_ticket_cannot_confirm_its_pending_grant(self):
        self.promote()
        self.poller.stage = "Needs you"
        self.assert_take_refused_with_pending_grant()

    def test_a_retired_resource_stays_visible_and_drainable(self):
        self.request(7)
        self.request(8)
        (self.database.parent.parent / "fleet.toml").write_text(EXAMPLE)
        (listed,) = self.request()[1]["resources"]
        self.assertEqual((listed["resource"], listed["retired"], listed["holder"]["issue"]), ("window", True, 7))
        self.assertEqual(self.request(8, "take")[0], 409)
        self.assertEqual(self.request(7, "release")[0], 200)
        self.assertEqual(self.request(8, "take"), (200, {
            "granted": True, "holder": 8, "position": 0, "budget": 60, "elapsed": 0, "left": 60, "over": 0}))
        self.assertEqual(self.request(7, "release")[0], 200)
        self.assertEqual(self.request(7, "take")[0], 409)
        self.assertEqual(self.request(8, "release")[0], 200)
        self.assertEqual(self.request(8, "release")[0], 200)
        self.assertEqual(self.request(8, "take")[0], 409)
        self.assertEqual(self.request()[1]["resources"], [])

    def age(self, seconds, issue=7):
        with open_project(self.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = ? AND state = 'held'",
                (store._clock() - seconds, issue))

    def test_take_reports_the_default_and_configured_budget_and_the_clock(self):
        status, body = self.request(7)
        self.assertEqual(status, 200)
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (60, 0, 60, 0))
        self.age(2 * 60 + 30)
        body = self.request(7)[1]
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (60, 2, 58, 0))
        path = self.database.parent.parent / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 15\n")
        self.age(18 * 60 + 30)
        body = self.request(7)[1]
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (15, 18, 0, 3))
