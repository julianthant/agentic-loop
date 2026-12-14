import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from fleet.cli import main
from fleet.github.client import GitHub
from fleet.github.tickets import create_ticket
from tests.cli.test_ticket import BODY, TRACKING
from tests.tracking.poller.test_blockers import BlockerGh


class UnblockTest(unittest.TestCase):
    def setUp(self):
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
        self.assertEqual(self.gh.comments[-1]["body"], "Fleet removed the blocked-by link to sample/first#3.")
        self.assertFalse(json.loads(self.invoke(3)[1])["removed"])
        self.assertEqual(self.gh.names().count("RemoveBlockedBy"), 1)

    def test_a_manual_link_is_never_removed(self):
        self.assertFalse(json.loads(self.invoke(4)[1])["removed"])
        self.assertNotIn("RemoveBlockedBy", self.gh.names())

    def test_failed_mutation_has_no_success_receipt(self):
        self.gh.fail.add("RemoveBlockedBy")
        code, out, err = self.invoke(3)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("RemoveBlockedBy refused", err)
        self.assertEqual(len(self.gh.comments), 1)
