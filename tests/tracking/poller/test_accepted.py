import unittest
from urllib.parse import urlencode

from fleet.tracking.poller import Poller, Response
from tests.tracking.poller.test_poller import PROJECT, Clock, FakeGitHub


class AcceptedPageTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.github = FakeGitHub()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)

    def test_only_a_page_that_passes_validation_is_reported(self):
        seen = []
        self.poller.on_accepted_page(lambda: seen.append(self.github.rest_calls[-1][0]))
        rejected = ("issues", "pulls", "branches", "actions/runs")
        for path in (f"/repos/sample/first/{name}?" for name in rejected):
            self.github.rest = self.rejecting(self.github.rest, path)
        self.poller.poll()
        self.assertEqual(seen, ["/repos/sample/first/milestones?per_page=100&page=1&state=all"])

    def rejecting(self, read, prefix):
        def rest(path, etag, deadline=None):
            reply = read(path, etag, deadline)
            return Response(200, {}, {"message": "unexpected"}) if path.startswith(prefix) else reply
        return rest

    def test_a_malformed_row_is_not_accepted_until_a_valid_page(self):
        cases = (
            ("/issues?per_page=100&page=1&state=all", [{}], [{"number": 1}]),
            ("/pulls?per_page=100&page=1&state=open", [{}], [{"number": 2}]),
            ("/branches?", [{"name": "main"}], [{"name": "main", "commit": {"sha": "abc"}}]),
            ("/actions/runs?", {"workflow_runs": [{}]}, {"workflow_runs": [{"id": 9}]}),
            ("/milestones?", [{}], [{"number": 4}]),
        )
        for marker, broken, valid in cases:
            with self.subTest(marker=marker):
                seen = self.accepted_after(marker, broken, None)
                self.assertEqual(seen, [])
                seen = self.accepted_after(marker, broken, valid, fresh=False)
                self.assertEqual([path for path in seen if marker in path], seen)
                self.assertEqual(len(seen), 1)
                self.assertNotIn("page=2", seen[0])

    def accepted_after(self, marker, broken, valid, fresh=True):
        if fresh:
            self.setUp()
        seen = []
        self.poller.on_accepted_page(lambda: seen.append(self.github.rest_calls[-1][0]))
        self.github.rest = self.scripted(marker, broken, valid)
        if not fresh:
            self.clock.now += 3
        self.poller.poll()
        self.assertFalse(any("page=2" in path for path, _ in self.github.rest_calls))
        return seen

    def scripted(self, marker, broken, valid):
        github = self.github

        def rest(path, etag, deadline=None):
            github.rest_calls.append((path, etag))
            if valid is not None and marker in path:
                return Response(200, {}, valid)
            if "/actions/runs?" in path:
                return Response(200, {}, broken if isinstance(broken, dict) else {"workflow_runs": [{}]})
            if any(part in path for part in ("/issues?", "/pulls?", "/branches?", "/milestones?")):
                return Response(200, {}, broken if isinstance(broken, list) else [{}])
            return Response(200, {}, {"message": "unexpected"})

        return rest

    def test_a_failed_ticket_count_leaves_the_milestone_and_is_retried(self):
        path = "/repos/sample/first/milestones?per_page=100&page=1&state=all"
        self.github.serve(path, [{"number": 3, "title": "Cut"}], '"one"')
        status = [500]
        for state in ("open", "closed"):
            query = f'repo:sample/first milestone:"Cut" type:Task,Bug is:issue state:{state}'
            self.github.replies["/search/issues?" + urlencode({"q": query, "per_page": 1})] = (
                lambda etag: Response(status[0], {}, {"total_count": 1}))
        self.poller.poll()
        self.assertEqual(self.poller.snapshot(PROJECT["repository"])["milestones"]["data"][3],
                         {"number": 3, "title": "Cut"})
        status[0] = 200
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(self.poller.snapshot(PROJECT["repository"])["milestones"]["data"][3]["tickets"],
                         {"open": 1, "closed": 1})


if __name__ == "__main__":
    unittest.main()
