import json
from hashlib import sha256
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
from tests.config import write_workflows

EXAMPLE = (Path(__file__).resolve().parents[3] / "docs" / "config" / "fleet.toml").read_text()


class CustodyPoller(FakePoller):
    def issue(self, repository, number, *, caller="issues"):
        return self.issues[number], {"cards": [{"id": f"card-{number}", "stage": {"name": self.stage}}]}


class CustodyHTTPTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        write_workflows(root, "release.yml")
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

    def pin(self, issue, seconds):
        moment = 1_700_000_000.0
        real = open_project

        def opened(path, *, clock=None, accounts=None):
            return real(path, clock=lambda: moment, accounts=accounts)

        self.enterContext(patch("fleet.tracking.api.custody.open_project", opened))
        with real(self.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE custody SET since = ? WHERE resource = 'window' AND issue = ? AND state = 'held'",
                (moment - seconds, issue))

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

    def operator_endpoint(self, digest):
        server = self.enterContext(make_server(("127.0.0.1", 0), self.tracking, token="shared",
                                               operator_digest=digest))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/custody?repo=team/project"

        def post(action, token=None):
            body = {"owner": "operator", "action": action, "resource": "window"}
            if action == "take":
                body["reason"] = "profile"
            headers = {"Content-Type": "application/json", "Authorization": "Bearer shared"}
            if token is not None:
                headers["X-Fleet-Operator-Token"] = token
            try:
                response = urlopen(Request(url, data=json.dumps(body).encode(), headers=headers), timeout=5)
            except HTTPError as error:
                response = error
            with response:
                return response.status

        return post

    def test_worker_authority_cannot_take_start_or_release_operator_custody(self):
        post = self.operator_endpoint(sha256(b"private").hexdigest())
        for token in (None, "shared", "wrong"):
            self.assertEqual(post("take", token), 403)
        self.assertIsNone(self.request()[1]["resources"][0]["holder"])
        self.assertEqual(post("take", "private"), 200)
        self.assertEqual(self.request(7)[1]["position"], 1)
        before = self.request()[1]
        for action in ("take", "started", "release"):
            for token in (None, "shared", "wrong"):
                self.assertEqual(post(action, token), 403)
                self.assertEqual(self.request()[1], before)
                with open_project(self.database) as store:
                    self.assertEqual(custody.unstarted(store, 0), {"window"})
        self.assertEqual(post("started", "private"), 200)
        with open_project(self.database) as store:
            self.assertEqual(custody.unstarted(store, 0), set())
        self.assertEqual(post("release", "private"), 200)
        self.assertEqual(self.request()[1]["resources"][0]["holder"]["issue"], 7)

    def test_missing_or_shared_operator_configuration_fails_closed(self):
        for digest in (None, sha256(b"shared").hexdigest()):
            post = self.operator_endpoint(digest)
            self.assertEqual(post("take", "shared"), 403)
        self.assertIsNone(self.request()[1]["resources"][0]["holder"])

    def test_operator_queues_between_coders_and_passes_the_grant_on_release(self):
        self.assertTrue(self.request(7)[1]["granted"])
        with open_project(self.database) as store:
            for _ in range(2):
                result = custody.operator_take(store, "window", "profile checkout")
                self.assertEqual(result, {"granted": False, "holder": 7, "position": 1})
            with self.assertRaises(custody.NotHolder):
                custody.operator_release(store, "window")
        self.assertEqual(self.request(8)[1]["position"], 2)
        (listed,) = self.request()[1]["resources"]
        self.assertEqual(listed["holder"]["issue"], 7)
        self.assertEqual(listed["queue"][0]["owner"], "operator")
        self.assertEqual(self.request(7, "release")[0], 200)
        (listed,) = self.request()[1]["resources"]
        self.assertEqual(listed["holder"]["owner"], "operator")
        self.assertEqual(listed["holder"]["reason"], "profile checkout")
        self.assertEqual(self.request(8)[1]["holder"], "operator")
        with open_project(self.database) as store:
            custody.operator_release(store, "window")
            custody.operator_release(store, "window")
        (listed,) = self.request()[1]["resources"]
        self.assertEqual((listed["holder"]["issue"], listed["queue"]), (8, []))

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
        self.pin(8, 0)
        self.assertEqual(self.request(8, "take"), (200, {
            "granted": True, "holder": 8, "position": 0, "fresh": True,
            "budget": 60, "elapsed": 0, "left": 60, "over": 0}))
        self.assertEqual(self.request(7, "release")[0], 200)
        self.assertEqual(self.request(7, "take")[0], 409)
        self.assertEqual(self.request(8, "release")[0], 200)
        self.assertEqual(self.request(8, "release")[0], 200)
        self.assertEqual(self.request(8, "take")[0], 409)
        self.assertEqual(self.request()[1]["resources"], [])

    def test_take_reports_the_default_and_configured_budget_and_the_clock(self):
        status, body = self.request(7)
        self.assertEqual(status, 200)
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (60, 0, 60, 0))
        self.pin(7, 2 * 60 + 30)
        body = self.request(7)[1]
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (60, 2.5, 57.5, 0))
        path = self.database.parent.parent / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 15\n")
        self.pin(7, 18 * 60 + 30)
        body = self.request(7)[1]
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (15, 18.5, 0, 3.5))

    def raw(self, issue):
        data = json.dumps(self.owners[issue] | {"action": "take", "resource": "window"}).encode()
        response = urlopen(Request(f"{self.base}&number={issue}", data=data,
                                   headers={"Content-Type": "application/json"}), timeout=5)
        with response:
            return response.status, response.read().decode()

    def test_a_repeat_at_thirty_seconds_keeps_a_clock_and_a_partial_minute_past_the_hour_is_over(self):
        body = self.request(7)[1]
        self.assertTrue(body["fresh"])
        self.pin(7, 30)
        body = self.request(7)[1]
        self.assertEqual((body["fresh"], body["elapsed"], body["left"], body["over"]), (False, 0.5, 59.5, 0))
        self.pin(7, 60 * 60 + 30)
        body = self.request(7)[1]
        self.assertFalse(body["fresh"])
        self.assertEqual(body["left"], 0)
        self.assertGreater(body["over"], 0)

    def test_a_fractional_budget_is_over_at_expiry(self):
        path = self.database.parent.parent / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = 1.5\n")
        body = self.request(7)[1]
        self.assertEqual((body["fresh"], body["budget"], body["left"]), (True, 1.5, 1.5))
        self.pin(7, 89)
        body = self.request(7)[1]
        self.assertEqual((body["elapsed"], body["left"], body["over"]), (89 / 60, 1.5 - 89 / 60, 0))
        self.assertNotEqual((body["elapsed"], body["left"]), (0, 1.5))
        self.pin(7, 90)
        body = self.request(7)[1]
        self.assertFalse(body["fresh"])
        self.assertEqual((body["budget"], body["elapsed"], body["left"], body["over"]), (1.5, 1.5, 0, 0))
        self.pin(7, 119)
        self.assertEqual(self.request(7)[1]["over"], 119 / 60 - 1.5)
        self.pin(7, 120)
        self.assertEqual(self.request(7)[1]["over"], 2 - 1.5)

    def test_a_non_finite_budget_is_an_hour_of_standard_json(self):
        path = self.database.parent.parent / "fleet.toml"
        path.write_text(path.read_text() + "max_minutes = inf\n")
        status, text = self.raw(7)
        self.assertEqual(status, 200)
        self.assertNotIn("Infinity", text)
        self.assertNotIn("NaN", text)
        body = json.loads(text)
        self.assertEqual(body["budget"], 60)
        self.assertTrue(body["fresh"])

    def test_the_grant_clock_stays_on_the_holder_that_committed_the_take(self):
        real = custody.take

        def take_then_replace(store, resource, issue, **kwargs):
            result = real(store, resource, issue, **kwargs)
            if result.get("granted") and issue == 7:
                custody.release(store, resource, issue, **self.owners[7])
                custody.take(store, resource, 8, **self.owners[8])
                store._connection.execute(
                    "UPDATE custody SET since = ? WHERE resource = ? AND issue = 8 AND state = 'held'",
                    (store._clock() - 600, resource))
            return result

        with patch("fleet.tracking.api.custody.custody.take", take_then_replace):
            status, body = self.request(7)
        self.assertEqual(status, 200)
        self.assertEqual(body["holder"], 7)
        self.assertEqual((body["budget"], body["elapsed"], body["left"]), (60, 0, 60))
        listed = self.request()[1]["resources"][0]
        self.assertEqual(listed["holder"]["issue"], 8)

    def test_the_grant_clock_survives_a_release_before_the_response_is_built(self):
        real = custody.take

        def take_then_release(store, resource, issue, **kwargs):
            result = real(store, resource, issue, **kwargs)
            if result.get("granted"):
                custody.release(store, resource, issue, **self.owners[issue])
            return result

        with patch("fleet.tracking.api.custody.custody.take", take_then_release):
            status, body = self.request(7)
        self.assertEqual(status, 200)
        self.assertEqual((body["granted"], body["holder"], body["budget"], body["elapsed"], body["left"]),
                         (True, 7, 60, 0, 60))
        self.assertIsNone(self.request()[1]["resources"][0]["holder"])
