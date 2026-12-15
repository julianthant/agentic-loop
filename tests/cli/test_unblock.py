import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from fleet.loop.run.inputs import read_ticket
from tests.github.fake import FakeGh
from tests.loop.run.support import row


class BlockerGh(FakeGh):
    def __init__(self):
        super().__init__()
        self.links = [{"id": "I3", "number": 3, "repository": {"nameWithOwner": "team/project"}}]
        self.body = "Outcome: x.\nBlocked by: #3, other/project#3, #5\nGate: none\n"

    def __call__(self, args, payload):
        reply = super().__call__(args, payload)
        if args[2] == "PATCH":
            self.body = json.loads(payload)["body"]
        return reply

    def graphql(self, name, variables):
        if name == "BlockerLinks":
            first = variables["after"] is None
            nodes = [{"id": "other", "number": 3, "repository": {"nameWithOwner": "other/project"}},
                     {"id": "I4", "number": 4, "repository": {"nameWithOwner": "team/project"}}] if first else self.links
            page = {"nodes": nodes, "pageInfo": {"hasNextPage": first, "endCursor": "next" if first else None}}
            issue = {"id": "I41", "body": self.body, "blockedBy": page}
            return {"viewer": {"login": "requester"}, "repository": {"issue": issue}}
        if name == "RemoveBlockedBy":
            self.links.remove(next(link for link in self.links if link["id"] == variables["blocker"]))
            return {"removeBlockedBy": {"issue": {"id": variables["issue"]}, "blockingIssue": {"id": variables["blocker"]}}}
        return super().graphql(name, variables)


class UnblockTest(unittest.TestCase):
    def setUp(self):
        self.gh = BlockerGh()

    def invoke(self, *options):
        out, err = io.StringIO(), io.StringIO()
        with (patch("fleet.cli.ticket.GitHub", lambda: GitHub(self.gh)),
              patch("fleet.cli.ticket.tracking", return_value=[{"repository": "team/project", "board": 2}]),
              patch("fleet.cli.ticket.load_project", return_value={"repository": "team/project"}),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ticket", "--unblock", "41", "--blocker", "3", *options])
        return code, out.getvalue(), err.getvalue()

    def test_remove_only_the_named_live_link_and_explain_it_once(self):
        code, out, err = self.invoke("--reason", "The prerequisite was waived.")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["removed"])
        self.assertEqual(self.gh.links, [])
        self.assertIn(("RemoveBlockedBy", {"issue": "I41", "blocker": "I3"}), self.gh.calls)
        code, out, err = self.invoke()
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(json.loads(out)["removed"])
        self.assertIn("not blocked by #3", out)
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)
        comments = [fields["body"] for name, fields in self.gh.calls if name == "POST repos/team/project/issues/41/comments"]
        self.assertEqual(comments, ["Fleet removed #3 as a blocker at requester's request. The prerequisite was waived."])

    def test_default_command_records_the_orchestrator_request(self):
        self.assertEqual(self.invoke()[0], 0)
        self.assertIn("orchestrator", self.gh.calls[-1][1]["body"])

    def test_failed_read_or_write_does_not_report_success(self):
        for operation in ("BlockerLinks", "RemoveBlockedBy"):
            self.gh.fail = {operation}
            code, out, err = self.invoke()
            self.assertEqual((code, out), (1, ""))
            self.assertIn(operation, err)
            self.assertFalse(any(name.startswith("POST") for name in self.gh.names()))


class UnblockBodyTest(unittest.TestCase):
    def setUp(self):
        self.gh = BlockerGh()

    invoke = UnblockTest.invoke

    def readiness(self):
        polled = [{"number": link["number"], "state": "OPEN", "repository": link["repository"]} for link in self.gh.links]
        ticket = row(41, body=self.gh.body) | {"repository_url": "https://api.github.com/repos/team/project",
                                                "blocked_by": polled}
        return read_ticket(ticket)[0].open_blockers

    def test_unblock_drops_only_the_local_reference_from_the_body(self):
        self.assertEqual(self.readiness(), (3, 3, 5))
        code, out, err = self.invoke()
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["removed"])
        self.assertEqual(self.gh.body, "Outcome: x.\nBlocked by: other/project#3, #5\nGate: none\n")
        self.assertEqual(self.readiness(), (3, 5))

    def test_the_last_reference_leaves_blocked_by_none(self):
        self.gh.body = "Blocked by: `#3`\n"
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual((self.gh.body, self.readiness()), ("Blocked by: none\n", ()))

    def test_a_retry_after_a_failed_removal_finishes_once(self):
        self.gh.fail = {"RemoveBlockedBy"}
        self.assertEqual(self.invoke()[0], 1)
        self.assertEqual(self.gh.body, "Outcome: x.\nBlocked by: other/project#3, #5\nGate: none\n")
        self.gh.fail = set()
        code, out, _ = self.invoke()
        self.assertEqual((code, json.loads(out)["removed"], self.gh.links), (0, True, []))
        self.assertEqual(sum(name.startswith("PATCH") for name in self.gh.names()), 1)
        self.assertEqual(self.gh.names().count("POST repos/team/project/issues/41/comments"), 1)

    def test_a_body_reference_left_by_an_earlier_unblock_is_cleared(self):
        self.gh.links = []
        code, out, _ = self.invoke()
        self.assertEqual((code, json.loads(out)["removed"]), (0, True))
        self.assertNotIn("RemoveBlockedBy", self.gh.names())
        self.assertEqual(self.readiness(), (3, 5))
