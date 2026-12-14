import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.reviews import reviewable
from fleet.tracking.api import Project, Tracking
from fleet.tracking.poller import Poller, Response
from tests.tracking.poller.test_poller import PROJECT, Clock, FakeGitHub


class BlockerFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.clock, self.api = Clock(), FakeGitHub()
        self.poller = Poller([PROJECT], self.api, clock=self.clock)
        database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.sqlite3"
        self.tracking = Tracking({PROJECT["repository"]: Project(database, 2)}, self.poller)
        root = "/repos/sample/first/issues"
        issue = {"number": 41, "node_id": "I41", "state": "open", "updated_at": "unchanged",
                 "type": {"name": "Task"}, "milestone": {"title": "M1"}, "body": "Kind: backend\nBranch: task/x",
                 "issue_dependencies_summary": {"total_blocked_by": 1}}
        self.api.serve(root + "?per_page=100&page=1&state=all&sort=updated&direction=desc", [issue], "one")
        card = {"id": "card", "project": {"number": 2, "owner": {"login": "sample"}}, "status": {"name": "Todo"}}
        details = self.api.issue_details("I41")
        details["projectItems"]["nodes"] = [card]
        self.api.issue_details = lambda _: details
        self.path = root + "/41/dependencies/blocked_by?per_page=100&page=1"

    def check_gates(self, state, blocked):
        if state:
            link = {"number": 3, "state": state, "repository_url": "https://api.github.com/repos/other/project"}
            self.api.serve(self.path, [link], state)
        self.poller.poll()
        row, = self.tracking.read("issues", PROJECT["repository"], None)["data"]
        ticket, info = read_ticket(row)
        self.assertEqual(ticket.open_blockers, (3,) if blocked else ())
        self.assertEqual([action.kind for action in decide([ticket], [], self.clock.now)], [] if blocked else ["start"])
        self.assertEqual(reviewable(None, SimpleNamespace(branch="task/x"), False, ticket, info), not blocked)
        self.clock.now += 3

    def test_first_poll_after_close_or_reopen_updates_both_gates_without_a_ticket_edit(self):
        self.check_gates("open", True)
        self.check_gates("closed", False)
        self.check_gates("open", True)
        self.assertEqual(len(self.api.graph_calls), 1)

    def test_refresh_failure_keeps_the_known_blocker_and_retries(self):
        self.check_gates("open", True)
        self.api.replies[self.path] = lambda tag: Response(503, {}, None)
        self.check_gates(None, True)
        self.assertTrue(self.poller.snapshot(PROJECT["repository"])["issue_details"]["error"])
        self.check_gates("closed", False)

    def test_failed_refresh_after_close_holds_both_gates_until_a_read_succeeds(self):
        self.check_gates("open", True)
        self.check_gates("closed", False)
        self.api.replies[self.path] = lambda tag: Response(503, {}, None)
        self.check_gates(None, True)
        row, = self.tracking.read("issues", PROJECT["repository"], None)["data"]
        self.assertEqual([link["state"] for link in row["blocked_by"]], ["CLOSED"])
        self.check_gates("open", True)
        self.check_gates("closed", False)

    def test_empty_link_read_keeps_refreshing_while_the_summary_reports_a_blocker(self):
        self.api.serve(self.path, [], "empty")
        self.check_gates(None, False)
        self.check_gates("open", True)
        self.assertEqual(len(self.api.graph_calls), 1)
