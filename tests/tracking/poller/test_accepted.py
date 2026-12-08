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
