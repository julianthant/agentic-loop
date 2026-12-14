import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from fleet.github.tickets import create_ticket
from tests.cli.test_ticket import BODY, TRACKING
from tests.tracking.poller.test_blockers import BlockerGh, isolated_store


class UnblockTest(unittest.TestCase):
    def setUp(self):
        isolated_store(self)
        self.gh = BlockerGh()
        create_ticket(GitHub(self.gh), BODY.replace(", other/plans#4", ""), lambda: ("sample/first", 2),
                      lambda repo: TRACKING["milestones"]["data"].values())
        self.gh.add(4, "manual")

    def invoke(self, number):
        out, err = io.StringIO(), io.StringIO()
        with (patch("fleet.cli.ticket.GitHub", lambda: GitHub(self.gh)),
              patch("fleet.cli.ticket.tracking", return_value=[{"repository": "sample/first", "board": 2}]),
              patch("fleet.cli.ticket.load_project", return_value={"repository": "sample/first"}),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["ticket", "--unblock", "41", "--blocker", str(number)])
        return code, out.getvalue(), err.getvalue()

    def test_only_the_named_link_is_removed_and_recorded_once(self):
        code, out, err = self.invoke(3)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["removed"])
        self.assertEqual([link["number"] for link in self.gh.links], [4])
        self.assertEqual(self.gh.comments[-1]["body"], "Fleet removed the blocked-by link to sample/first#3. <!-- fleet-unblocked:E3 -->")
        self.assertFalse(json.loads(self.invoke(3)[1])["removed"])
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)

    def test_explicit_unblock_needs_only_the_named_live_link(self):
        self.gh.events.clear()
        self.gh.comments.clear()
        code, out, err = self.invoke(4)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["removed"])
        self.assertEqual([link["number"] for link in self.gh.links], [3])
        self.assertIn("sample/first#4", self.gh.comments[-1]["body"])
        self.assertFalse(json.loads(self.invoke(4)[1])["removed"])
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)

    def test_failed_mutation_has_no_success_receipt(self):
        self.gh.fail.add("RemoveBlockedBy")
        code, out, err = self.invoke(3)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("RemoveBlockedBy refused", err)
        self.assertEqual(len(self.gh.comments), 1)

    def test_manual_replacement_during_history_read_is_preserved(self):
        self.gh.replace_during_read = True
        self.assertFalse(json.loads(self.invoke(3)[1])["removed"])
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_retry_records_confirmed_removal_when_comment_failed(self):
        self.check_retry("before")

    def test_retry_does_not_duplicate_a_comment_after_a_lost_reply(self):
        self.check_retry("after")

    def check_retry(self, failure):
        self.gh.comment_failure = failure
        self.assertEqual(self.invoke(3)[0], 1)
        self.assertEqual(self.invoke(3)[0], 0)
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)
        self.assertEqual(len(self.gh.comments), 2)
        self.assertIn("removed", self.gh.comments[-1]["body"])

    def test_a_foreign_copy_cannot_complete_the_pending_removal(self):
        self.gh.comment_failure = "before"
        self.assertEqual(self.invoke(3)[0], 1)
        body = self.gh.calls[-1][1]["body"]
        self.gh.comments.append({"body": body, "author": {"id": "foreign"}})
        self.assertEqual(self.invoke(3)[0], 0)
        self.assertEqual([c["author"]["id"] for c in self.gh.comments if c["body"] == body],
                         ["foreign", "writer"])
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)
