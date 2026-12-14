import unittest

from fleet.tracking.poller import Poller, Response

from .test_poller import PROJECT, Clock, FakeGitHub


class BlockerRefreshTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.github = FakeGitHub()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)

    def test_a_blocker_that_closes_or_reopens_refreshes_its_dependents_links(self):
        full = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        links = {"total_blocked_by": 1}
        blocker = {"number": 1, "node_id": "issue-1", "state": "open", "updated_at": "first"}
        rows = [blocker,
                {"number": 2, "node_id": "issue-2", "state": "open", "updated_at": "first",
                 "issue_dependencies_summary": links},
                {"number": 4, "node_id": "issue-4", "state": "open", "updated_at": "first"},
                {"number": 5, "node_id": "issue-5", "state": "open", "updated_at": "first",
                 "issue_dependencies_summary": links}]
        self.github.serve(full, rows, '"baseline"')
        states = {1: "open", 4: "open"}

        def blocked_by(dependent, blocker_number):
            path = f"/repos/sample/first/issues/{dependent}/dependencies/blocked_by?per_page=100&page=1"
            self.github.replies[path] = lambda _: Response(200, {}, [{
                "number": blocker_number, "state": states[blocker_number],
                "repository_url": "https://api.github.com/repos/sample/first"}])
            return path

        second, fifth = blocked_by(2, 1), blocked_by(5, 4)

        def reads(path):
            return sum(called == path for called, _ in self.github.rest_calls)

        def shown(number):
            return self.poller.snapshot(PROJECT["repository"])["issue_details"]["data"][number]["blocked_by"]

        self.poller.poll()
        self.assertEqual(shown(2)[0]["state"], "OPEN")
        self.assertEqual((reads(second), reads(fifth)), (1, 1))

        for state, since in (("closed", "02%3A46%3A39Z"), ("open", "02%3A46%3A42Z")):
            with self.subTest(state=state):
                states[1] = state
                delta = f"/repos/sample/first/issues?per_page=100&page=1&state=all&since=1970-01-01T{since}"
                self.github.serve(delta, [blocker | {"state": state, "updated_at": state}], f'"{state}"')
                before = reads(second), reads(fifth)
                self.clock.now += 3
                self.poller.poll()
                self.assertEqual(shown(2), [{"number": 1, "state": state.upper(),
                                             "repository": {"nameWithOwner": "sample/first"}}])
                self.assertEqual((reads(second), reads(fifth)), (before[0] + 1, before[1]))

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
            return path

        second, fifth = blocked_by(2, 1), blocked_by(5, 4)

        def reads(path):
            return sum(called == path for called, _ in self.github.rest_calls)

        def shown(number):
            return self.poller.snapshot(PROJECT["repository"])["issue_details"]["data"][number]["blocked_by"]

        self.poller.poll()
        self.assertEqual(shown(2)[0]["state"], "CLOSED")
        states[1] = "open"
        delta = "/repos/sample/first/issues?per_page=100&page=1&state=all&since=1970-01-01T02%3A46%3A39Z"
        self.github.serve(delta, [{"number": 1, "node_id": "issue-1", "state": "open", "updated_at": "reopened"}],
                          '"reopened"')
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(shown(2), [{"number": 1, "state": "OPEN", "repository": {"nameWithOwner": "sample/first"}}])
        self.assertEqual((reads(second), reads(fifth)), (2, 1))

        self.github.serve(delta.replace("39Z", "42Z"), [], '"quiet"')
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual((reads(second), reads(fifth)), (2, 1))
