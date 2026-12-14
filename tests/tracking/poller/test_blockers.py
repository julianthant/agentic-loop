import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.github.client import GitHub
from fleet.github.tickets import TicketFailed, create_ticket, link_blockers
from fleet.loop.run.inputs import read_ticket
from fleet.store import open_project, seats
from fleet.store.accounts import AccountsStore
from fleet.tracking.poller import Poller, Response
from tests.cli.test_ticket import BODY, TRACKING
from tests.github.fake import FakeGh
from tests.tracking.poller.test_poller import PROJECT, Clock, FakeGitHub


class BlockerGh(FakeGh):
    def __init__(self):
        super().__init__()
        self.replace_during_read = False
        self.reappear = False
        self.comment_failure = None
        self.concurrent_add = False
        self.events = []
        self.comments = []
        self.links = []
        self.body = BODY.replace("#3, other/plans#4", "none")

    def add(self, number, event):
        node = {"id": f"I{number}", "number": number, "state": "OPEN",
                "repository": {"nameWithOwner": "sample/first"}}
        self.links.append(node)
        self.events.append({"id": event, "blockingIssue": node, "actor": {"id": "writer"}})

    def graphql(self, name, variables):
        if name == "BlockerWriter":
            return {"viewer": {"id": "writer"}}
        if name == "BeforeBlocker":
            return {"viewer": {"id": "writer"}, "node": {"blockedBy": {"nodes": list(self.links)},
                                                          "timelineItems": {"nodes": self.events[-1:]}}}
        if name == "AddBlockedBy":
            self.add(int(variables["blocker"][1:]), "E3")
            if self.concurrent_add:
                self.links.clear()
                self.add(3, "replacement")
            return {"addBlockedBy": {"issue": {"id": "I41", "timelineItems": {"nodes": self.events[-2:]}}}}
        if name == "BlockerState":
            events = list(self.events) if not variables.get("events") else []
            older = (self.replace_during_read or self.reappear) and not variables.get("events")
            links = [] if self.reappear and older else list(self.links)
            if variables.get("events"):
                self.reappear = False
            if self.replace_during_read and variables.get("events"):
                self.replace_during_read = False
                self.links = [link for link in self.links if link["number"] != 3]
                self.add(3, "manual")
            return {"repository": {"issue": {"id": "I41", "body": self.body, "state": "OPEN",
                    "blockedBy": {"nodes": links}, "timelineItems": {"nodes": events,
                    "pageInfo": {"hasPreviousPage": older, "startCursor": "older"}},
                    "comments": {"nodes": list(self.comments), "pageInfo": {"hasPreviousPage": False}}}}}
        if name == "BlockerComments":
            return {"viewer": {"id": "writer"}, "node": {"comments": {"nodes": self.comments, "pageInfo": {"hasPreviousPage": False}}}}
        if name == "RemoveBlockedBy":
            node = next(link for link in self.links if link["id"] == variables["blocker"])
            self.links.remove(node)
            return {"removeBlockedBy": {"issue": {"id": "I41"}, "blockingIssue": node}}
        return super().graphql(name, variables)

    def __call__(self, args, payload):
        result = super().__call__(args, payload)
        if self.names()[-1].endswith("/comments"):
            failure, self.comment_failure = self.comment_failure, None
            if failure != "before":
                self.comments.append({"viewerDidAuthor": False, "author": {"id": "writer"},
                                      "body": self.calls[-1][1]["body"]})
            if failure:
                return self.reply(1, {"message": "lost comment reply"})
        return result


def isolated_store(case):
    directory = case.enterContext(tempfile.TemporaryDirectory())
    case.enterContext(patch.dict(os.environ, {"FLEET_CONFIG_DIR": directory}))
    root = Path(directory)
    (root / "fleet.toml").write_text('repository = "sample/first"\n')
    (root / "roadmap").mkdir()
    case.database = root / "roadmap" / "project.sqlite3"
    with open_project(case.database):
        pass
    AccountsStore(root / "accounts.sqlite3").reservations(seats.serve, [case.database])


class PollCase(unittest.TestCase):
    def setUp(self):
        isolated_store(self)
        self.gh = BlockerGh()
        self.enterContext(patch.object(GitHub, "__init__", lambda client: setattr(client, "_run", self.gh)))

    def prepare_poll(self):
        self.api = FakeGitHub()
        graphql = self.api.graphql

        def read(query, variables):
            if "BlockerState" in query:
                return Response(200, {}, {"data": self.gh.graphql("BlockerState", variables)})
            return graphql(query, variables)

        self.api.graphql = read
        self.clock = Clock()
        self.poller = Poller([PROJECT], self.api, clock=self.clock)
        root = "/repos/sample/first/issues"
        row = {"number": 41, "node_id": "I41", "state": "open", "body": self.gh.body}
        self.api.serve(root + "?per_page=100&page=1&state=all&sort=updated&direction=desc", [row], "1")
        self.api.serve(root + "/comments?per_page=100&page=1",
                       [comment | {"id": 1, "issue_url": "https://api.github.com/repos/sample/first/issues/41"}
                        for comment in self.gh.comments], "2")
        self.api.serve(root + "/41/dependencies/blocked_by?per_page=100&page=1",
                       [{"number": 3, "state": "open", "repository_url": "https://api.github.com/repos/sample/first"}],
                       "3")

    def blockers(self):
        self.poller.poll()
        sample = self.poller.snapshot("sample/first")
        details = sample["issue_details"]
        self.assertIsNone(details["error"])
        return read_ticket(sample["issues"]["data"][41] | details["data"][41])[0].open_blockers


class ExistingLinkTest(PollCase):
    def test_body_reference_linked_on_an_existing_ticket_is_reconciled(self):
        self.gh.resumed = {"id": "I41", "number": 41, "state": "OPEN", "body": BODY,
                           "blockedBy": {"nodes": []}}
        self.assertTrue(link_blockers(GitHub(), "sample/first", 41, [("sample/first", 3)]))
        self.assertEqual(len(self.gh.comments), 1)
        self.prepare_poll()
        self.assertEqual(self.blockers(), ())
        self.assertEqual(self.gh.links, [])

    def test_unrelated_wait_link_is_not_claimed(self):
        self.gh.resumed = {"id": "I41", "number": 41, "state": "OPEN", "body": self.gh.body,
                           "blockedBy": {"nodes": []}}
        self.assertTrue(link_blockers(GitHub(), "sample/first", 41, [("sample/first", 3)]))
        self.assertEqual(self.gh.comments, [])
        self.assertEqual(len(self.gh.links), 1)


class BlockerSyncTest(PollCase):
    def setUp(self):
        super().setUp()
        create_ticket(GitHub(), BODY.replace(", other/plans#4", ""), lambda: ("sample/first", 2),
                      lambda repo: TRACKING["milestones"]["data"].values())
        self.prepare_poll()

    def test_unchanged_rest_row_retries_after_the_live_body_catches_up(self):
        edited = self.gh.body
        self.gh.body = BODY
        self.assertEqual(self.blockers(), (3,))
        self.gh.body = edited
        self.clock.now += 3
        self.assertEqual(self.blockers(), ())
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)

    def test_different_account_store_can_use_the_same_project_receipt(self):
        with tempfile.TemporaryDirectory() as other, patch.dict(os.environ, {"FLEET_CONFIG_DIR": other}):
            AccountsStore(Path(other) / "accounts.sqlite3").reservations(seats.serve, [self.database])
            self.assertEqual(self.blockers(), ())
        self.assertEqual(self.gh.links, [])

    def test_body_removal_clears_the_gate_on_the_next_poll(self):
        self.assertEqual(self.blockers(), ())
        self.assertEqual(self.gh.links, [])
        self.assertIn("removed", self.gh.comments[-1]["body"])

    def test_manual_replacement_of_the_same_edge_stays_blocking(self):
        self.gh.links.clear()
        self.gh.add(3, "manual")
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_a_foreign_receipt_cannot_authorize_removal(self):
        self.gh.comments[0]["author"]["id"] = "foreign"
        with self.assertLogs("fleet.tracking.poller.blockers", level="WARNING") as logs:
            self.assertEqual(self.blockers(), (3,))
        self.assertIn("receipt", logs.output[0])
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_fresh_body_overrides_an_older_poll_snapshot(self):
        self.gh.body = BODY
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_a_malformed_declaration_cannot_clear_an_edge(self):
        self.gh.body = BODY.replace("#3, other/plans#4", "check with owner")
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_missing_receipt_preserves_a_manual_link_and_records_why(self):
        self.api.serve("/repos/sample/first/issues/comments?per_page=100&page=1", [], "no-comments")
        self.gh.comments.clear()
        with self.assertLogs("fleet.tracking.poller.blockers", level="WARNING") as logs:
            self.assertEqual(self.blockers(), (3,))
        self.assertIn("receipt", logs.output[0])
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_unconfirmed_removal_keeps_the_gate_closed(self):
        self.gh.fail.add("RemoveBlockedBy")
        self.poller.poll()
        sample = self.poller.snapshot("sample/first")["issue_details"]
        self.assertIn("blocker sync failed", sample["error"])
        self.assertEqual(sample["data"][41]["blocked_by"][0]["number"], 3)
        self.assertEqual(len(self.gh.comments), 1)

    def test_next_poll_finishes_a_removal_receipt_even_without_a_live_link(self):
        self.gh.comment_failure = "before"
        self.poller.poll()
        self.assertEqual(self.gh.links, [])
        self.assertEqual(len(self.gh.comments), 1)
        self.api.serve("/repos/sample/first/issues/41/dependencies/blocked_by?per_page=100&page=1", [], "4")
        self.clock.now += 3
        self.assertEqual(self.blockers(), ())
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)
        self.assertIn("removed", self.gh.comments[-1]["body"])

    def test_link_reappearing_during_pagination_is_deferred_even_with_the_same_event(self):
        self.gh.reappear = True
        with self.assertLogs("fleet.tracking.poller.blockers", level="WARNING"):
            self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_manual_replacement_while_reading_older_events_stays_blocking(self):
        self.gh.replace_during_read = True
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())


class AddReceiptTest(unittest.TestCase):
    def setUp(self):
        isolated_store(self)
        self.gh = BlockerGh()

    def publish(self, resume=None):
        return create_ticket(GitHub(self.gh), BODY.replace(", other/plans#4", ""), lambda: ("sample/first", 2),
                             lambda repo: TRACKING["milestones"]["data"].values(), resume=resume)

    def test_concurrent_same_actor_add_is_not_claimed(self):
        self.gh.concurrent_add = True
        with self.assertRaises(TicketFailed):
            self.publish()
        self.assertEqual(self.gh.comments, [])

    def test_resume_repairs_only_the_confirmed_add(self):
        self.check_resume("before")

    def test_resume_finds_an_add_receipt_after_a_lost_response(self):
        self.check_resume("after")

    def check_resume(self, failure):
        self.gh.comment_failure = failure
        with self.assertRaises(TicketFailed):
            self.publish()
        self.gh.resumed = {"id": "I41", "number": 41, "url": "url", "parent": {"id": "I9"},
                           "projectItems": {"nodes": [{"id": "CARD", "project": {"id": "BOARD"}}]},
                           "blockedBy": {"nodes": self.gh.links}}
        with tempfile.TemporaryDirectory() as other, patch.dict(os.environ, {"FLEET_CONFIG_DIR": other}):
            AccountsStore(Path(other) / "accounts.sqlite3").reservations(seats.serve, [self.database])
            self.publish(41)
        self.assertEqual(self.gh.names().count("AddBlockedBy"), 1)
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("E3", self.gh.comments[0]["body"])
