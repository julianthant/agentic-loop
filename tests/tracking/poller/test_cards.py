import unittest

from fleet.tracking.poller import Poller, Response

from .test_poller import PROJECT, Clock, FakeGitHub


class CardScanTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.github = FakeGitHub()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)

    def test_card_added_outside_fleet_to_an_unchanged_issue_appears_in_the_next_scan(self):
        path = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
        self.github.serve(path, [{"number": 1, "node_id": "issue-1", "state": "open"}], '"steady"')
        card = {"id": "card", "isArchived": False, "project": {"number": 2, "owner": {"login": "sample"}}}
        items = []
        graphql = self.github.graphql

        def graph(query, variables):
            if "CardScan" not in query:
                reply = graphql(query, variables)
                nodes = reply.data["data"]["nodes"]
                nodes[0]["projectItems"]["nodes"] = [card] if items else []
                return reply
            return Response(200, {}, {"data": {"repositoryOwner": {"projectV2": {"items": {
                "nodes": items, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})

        self.github.graphql = graph
        repository = PROJECT["repository"]
        self.poller.poll()
        self.clock.now += 30
        self.poller.poll()
        self.assertEqual(self.poller.snapshot(repository)["issue_details"]["data"][1]["cards"], [])

        items.append({"updatedAt": "2026-12-05T10:00:00Z", "isArchived": False,
                      "content": {"number": 1, "repository": {"nameWithOwner": repository}}})
        self.clock.now += 30
        self.poller.poll()
        self.assertEqual(self.poller.snapshot(repository)["issue_details"]["data"][1]["cards"], [card])
