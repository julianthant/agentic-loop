import unittest
from unittest.mock import patch

from fleet.github.client import GitHub
from fleet.github.tickets import create_ticket
from fleet.loop.run.inputs import read_ticket
from fleet.tracking.poller import Poller, Response
from tests.cli.test_ticket import BODY, TRACKING
from tests.github.fake import FakeGh
from tests.tracking.poller.test_poller import PROJECT, Clock, FakeGitHub


class BlockerGh(FakeGh):
    def __init__(self):
        super().__init__()
        self.events = []
        self.comments = []
        self.links = []
        self.body = BODY.replace("#3, other/plans#4", "none")

    def add(self, number, event):
        node = {"id": f"I{number}", "number": number, "state": "OPEN",
                "repository": {"nameWithOwner": "sample/first"}}
        self.links.append(node)
        self.events.append({"id": event, "blockingIssue": node})

    def graphql(self, name, variables):
        if name == "AddBlockedBy":
            self.add(int(variables["blocker"][1:]), "E3")
            return {"addBlockedBy": {"issue": {"id": "I41", "timelineItems": {"nodes": self.events[-1:]}}}}
        if name == "BlockerState":
            return {"repository": {"issue": {"id": "I41", "body": self.body, "state": "OPEN",
                    "blockedBy": {"nodes": self.links}, "timelineItems": {"nodes": self.events,
                    "pageInfo": {"hasPreviousPage": False}},
                    "comments": {"nodes": self.comments, "pageInfo": {"hasPreviousPage": False}}}}}
        if name == "RemoveBlockedBy":
            node = next(link for link in self.links if link["id"] == variables["blocker"])
            self.links.remove(node)
            return {"removeBlockedBy": {"issue": {"id": "I41"}, "blockingIssue": node}}
        return super().graphql(name, variables)

    def __call__(self, args, payload):
        result = super().__call__(args, payload)
        if self.names()[-1].endswith("/comments"):
            self.comments.append({"viewerDidAuthor": True, "body": self.calls[-1][1]["body"]})
        return result


class BlockerSyncTest(unittest.TestCase):
    def setUp(self):
        self.gh = BlockerGh()
        self.enterContext(patch.object(GitHub, "__init__", lambda client: setattr(client, "_run", self.gh)))
        create_ticket(GitHub(), BODY.replace(", other/plans#4", ""), lambda: ("sample/first", 2),
                      lambda repo: TRACKING["milestones"]["data"].values())
        self.api = FakeGitHub()
        graphql = self.api.graphql

        def read(query, variables):
            if "BlockerState" in query:
                return Response(200, {}, {"data": self.gh.graphql("BlockerState", variables)})
            return graphql(query, variables)

        self.api.graphql = read
        self.poller = Poller([PROJECT], self.api, clock=Clock())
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
        self.gh.comments[0]["viewerDidAuthor"] = False
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_fresh_body_overrides_an_older_poll_snapshot(self):
        self.gh.body = BODY
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_a_malformed_declaration_cannot_clear_an_edge(self):
        self.gh.body = BODY.replace("#3, other/plans#4", "check with owner")
        self.assertEqual(self.blockers(), (3,))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_unconfirmed_removal_keeps_the_gate_closed(self):
        self.gh.fail.add("RemoveBlockedBy")
        self.poller.poll()
        sample = self.poller.snapshot("sample/first")["issue_details"]
        self.assertIn("blocker sync failed", sample["error"])
        self.assertEqual(sample["data"][41]["blocked_by"][0]["number"], 3)
        self.assertEqual(len(self.gh.comments), 1)
