import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from tests.github.fake import FakeGh


class BlockerGh(FakeGh):
    def __init__(self):
        super().__init__()
        self.links = [{"id": "I3", "number": 3, "repository": {"nameWithOwner": "team/project"}}]

    def graphql(self, name, variables):
        if name == "BlockerLinks":
            first = variables["after"] is None
            nodes = [{"id": "other", "number": 3, "repository": {"nameWithOwner": "other/project"}},
                     {"id": "I4", "number": 4, "repository": {"nameWithOwner": "team/project"}}] if first else self.links
            page = {"nodes": nodes, "pageInfo": {"hasNextPage": first, "endCursor": "next" if first else None}}
            return {"viewer": {"login": "requester"}, "repository": {"issue": {"id": "I41", "blockedBy": page}}}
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
        self.assertEqual(comments, ["Fleet removed #3 as a blocker at requester's request. The prerequisite was waived.\n\n"
                                    "Posted by Fleet"])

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
