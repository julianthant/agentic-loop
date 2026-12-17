import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fleet.execution import edit
from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.reviews import reviewable
from fleet.store import execution, open_project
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
                 "title": "[App] Add field", "type": {"name": "Task"}, "milestone": {"number": 1, "title": "M1"},
                 "body": "Kind: backend\nBranch: task/x",
                 "issue_dependencies_summary": {"total_blocked_by": 1}}
        parent = {"number": 40, "node_id": "I40", "state": "open", "updated_at": "unchanged",
                  "title": "[App] Add form", "type": {"name": "Feature"}, "milestone": issue["milestone"]}
        self.api.serve(root + "?per_page=100&page=1&state=all&sort=updated&direction=desc", [parent, issue], "one")
        self.api.serve(root + "/40/sub_issues?per_page=100&page=1",
                       [{"number": 41, "state": "open", "repository_url": "https://api.github.com/repos/sample/first"}], "child")
        card = {"id": "card", "project": {"number": 2, "owner": {"login": "sample"}}, "status": {"name": "Todo"}}
        details = self.api.issue_details("I41")
        details["projectItems"]["nodes"] = [card]
        details["parent"] = {"number": 40, "state": "OPEN", "repository": {"nameWithOwner": PROJECT["repository"]}}
        feature = self.api.issue_details("I40")
        self.api.issue_details = lambda node: feature if node == "I40" else details
        self.path = root + "/41/dependencies/blocked_by?per_page=100&page=1"

    def child(self):
        repo = PROJECT["repository"]
        return next(row for row in self.tracking.read("issues", repo, None)["data"] if row["number"] == 41)

    def check_gates(self, state, blocked, *, advance=360):
        if state:
            link = {"number": 3, "state": state, "repository_url": "https://api.github.com/repos/other/project"}
            self.api.serve(self.path, [link], state)
        self.poller.poll()
        with open_project(self.tracking.project(PROJECT["repository"]).database) as store:
            if not execution.state(store)[0]:
                changes = edit({41: self.child()["fleet_ticket"]}, {"scope": "ticket", "number": 41, "selected": True})
                self.assertTrue(execution.update(store, 0, "running", changes))
        row = self.child()
        self.assertTrue(row["fleet_ticket"]["selected"])
        ticket, info = read_ticket(row)
        self.assertEqual(ticket.open_blockers, (3,) if blocked else ())
        self.assertEqual([action.kind for action in decide([ticket], [], self.clock.now)], [] if blocked else ["start"])
        self.assertEqual(reviewable(None, SimpleNamespace(branch="task/x"), False, ticket, info), not blocked)
        self.clock.now += advance

    def test_cross_repo_blocker_waits_for_the_interval(self):
        self.check_gates("open", True, advance=357)
        self.check_gates("closed", True, advance=3)
        self.assertEqual(sum(path == self.path for path, _ in self.api.rest_calls), 1)
        self.check_gates("closed", False)
        self.assertEqual(sum(path == self.path for path, _ in self.api.rest_calls), 2)

    def test_first_due_poll_after_close_or_reopen_updates_both_gates_without_a_ticket_edit(self):
        self.check_gates("open", True)
        self.check_gates("closed", False)
        self.check_gates("open", True)
        self.assertEqual([v["ids"] for _, v in self.api.graph_calls if "ids" in v], [["I40", "I41"]])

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
        self.check_gates(None, True, advance=3)
        self.check_gates("open", True, advance=357)
        row = self.child()
        self.assertEqual([link["state"] for link in row["blocked_by"]], ["CLOSED"])
        self.check_gates("open", True)
        self.check_gates("closed", False)

    def test_empty_link_read_keeps_refreshing_while_the_summary_reports_a_blocker(self):
        self.api.serve(self.path, [], "empty")
        self.check_gates(None, False, advance=3)
        self.check_gates("open", False, advance=357)
        self.check_gates("open", True)
        self.assertEqual([v["ids"] for _, v in self.api.graph_calls if "ids" in v], [["I40", "I41"]])


class BlockerRefreshTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.github = FakeGitHub()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)

    def test_a_blocker_that_closes_or_reopens_refreshes_its_dependents_links(self):
        full = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        links = {"total_blocked_by": 1}
        blocker = {"number": 1, "node_id": "issue-1", "state": "open", "updated_at": "first",
                   "issue_dependencies_summary": {"total_blocked_by": 0}}
        rows = [blocker,
                {"number": 2, "node_id": "issue-2", "state": "open", "updated_at": "first",
                 "issue_dependencies_summary": links},
                {"number": 4, "node_id": "issue-4", "state": "open", "updated_at": "first",
                 "issue_dependencies_summary": {"total_blocked_by": 0}},
                {"number": 5, "node_id": "issue-5", "state": "open", "updated_at": "first",
                 "issue_dependencies_summary": links}]
        self.github.serve(full, rows, '"baseline"')
        states = {1: "open", 4: "open"}

        def blocked_by(dependent, blocker_number):
            path = f"/repos/sample/first/issues/{dependent}/dependencies/blocked_by?per_page=100&page=1"
            self.github.replies[path] = lambda _: Response(200, {}, [{
                "number": blocker_number, "state": states[blocker_number],
                "repository_url": "https://api.github.com/repos/sample/first"}])

        blocked_by(2, 1)
        blocked_by(5, 4)

        def shown(number):
            return self.poller.snapshot(PROJECT["repository"])["issue_details"]["data"][number]["blocked_by"]

        self.poller.poll()
        self.assertEqual(shown(2)[0]["state"], "OPEN")

        for state, since in (("closed", "02%3A46%3A39Z"), ("open", "02%3A46%3A42Z")):
            with self.subTest(state=state):
                delta = f"/repos/sample/first/issues?per_page=100&page=1&state=all&since=1970-01-01T{since}"
                self.github.serve(delta, [blocker | {"state": state, "updated_at": state}], f'"{state}"')
                self.clock.now += 3
                self.poller.poll()
                self.assertEqual(shown(2), [{"number": 1, "state": state.upper(),
                                             "repository": {"nameWithOwner": "sample/first"}}])

        self.assertEqual(sum("/dependencies/" in path for path, _ in self.github.rest_calls), 2)

    def test_a_reopened_blocker_first_seen_in_a_delta_refreshes_its_dependent(self):
        full = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        links = {"total_blocked_by": 1}
        self.github.serve(full, [
            {"number": 2, "node_id": "issue-2", "state": "open", "updated_at": "first",
             "issue_dependencies_summary": links},
            {"number": 5, "node_id": "issue-5", "state": "open", "updated_at": "first",
             "issue_dependencies_summary": links}], '"baseline"')
        states = {1: "closed", 4: "closed"}

        def blocked_by(dependent, blocker_number):
            path = f"/repos/sample/first/issues/{dependent}/dependencies/blocked_by?per_page=100&page=1"
            self.github.replies[path] = lambda _: Response(200, {}, [{
                "number": blocker_number, "state": states[blocker_number],
                "repository_url": "https://api.github.com/repos/sample/first"}])

        blocked_by(2, 1)
        blocked_by(5, 4)

        def shown(number):
            return self.poller.snapshot(PROJECT["repository"])["issue_details"]["data"][number]["blocked_by"]

        self.poller.poll()
        self.assertEqual(shown(2)[0]["state"], "CLOSED")
        delta = "/repos/sample/first/issues?per_page=100&page=1&state=all&since=1970-01-01T02%3A46%3A39Z"
        reopened = {"number": 1, "node_id": "issue-1", "state": "open", "updated_at": "reopened",
                    "issue_dependencies_summary": {"total_blocked_by": 0}}
        self.github.serve(delta, [reopened], '"reopened"')
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(shown(2), [{"number": 1, "state": "OPEN", "repository": {"nameWithOwner": "sample/first"}}])
        self.assertEqual(sum("/dependencies/" in path for path, _ in self.github.rest_calls), 2)

    def test_hourly_issue_details_budget_with_80_of_120_open_issues_blocked(self):
        root = "/repos/sample/first/issues"
        rows = [{"number": n, "node_id": str(n), "state": "open", "sub_issues_summary": {"total": 0},
                 "issue_dependencies_summary": {"total_blocked_by": int(n <= 80)}} for n in range(1, 121)]
        for page, batch in enumerate((rows[:100], rows[100:]), 1):
            self.github.serve(f"{root}?per_page=100&page={page}&state=open&sort=created&direction=asc",
                              batch, str(page))
        for n in range(1, 81):
            repo, number = ("other/project", 81) if n <= 40 else ("sample/first", 121)
            link = {"repository_url": f"https://api.github.com/repos/{repo}", "number": number, "state": "closed"}
            path = f"{root}/{n}/dependencies/blocked_by?per_page=100&page=1"
            self.github.replies[path] = lambda _, link=link: Response(200, {}, [link])

        start = self.clock.now
        for minute in range(60):
            self.clock.now = start + minute * 60
            self.poller.poll()
            details = self.poller.snapshot(PROJECT["repository"])["issue_details"]
            self.assertFalse(details["error"])
            self.assertEqual(len(details["data"]), 120)
            self.assertEqual(sum(d["blocked_by"][0]["state"] == "CLOSED"
                                 for d in details["data"].values() if d["blocked_by"]), 80)
        rest = self.poller.status()["rest"]
        points = rest["points_last_hour_by_source"]["issue_details"]
        self.assertEqual(points, 800)
        self.assertLess(points, rest["hourly_limit"] / 4)
