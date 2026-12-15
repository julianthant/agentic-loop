from unittest import TestCase

from fleet.github.cards import CardFieldError, CardWriteError, CardWriter
from fleet.tracking.poller import Poller, Response


class FakeGitHub:
    def __init__(self):
        self.rest_calls = []
        self.graph_calls = []
        self.writes = []
        self.stage = "Todo"

    def rest(self, path, etag, deadline=None):
        self.rest_calls.append((path, etag))
        if path.endswith("/issues/8"):
            return Response(404, {}, {})
        if path.endswith("/issues/9"):
            return Response(200, {}, {"number": 9, "node_id": "old", "body": "Old issue"})
        if etag == '"stable"':
            return Response(304, {}, None)
        data = []
        if "/issues?" in path:
            data = [{"number": 7, "node_id": "issue", "body": "Open issue"}]
        elif "/issues/comments?" in path:
            data = [{"id": 12, "body": "A comment", "issue_url": "https://api.github.com/repos/team/project/issues/7"}]
        elif "/issues/7/comments?" in path:
            data = [{"id": 12, "body": "A comment"}]
        elif "/actions/runs?" in path:
            data = {"workflow_runs": []}
        return Response(200, {"etag": '"stable"'}, data)

    def graphql(self, query, variables):
        self.graph_calls.append(variables)
        if "query CardField" in query:
            return Response(200, {}, {"data": {
                "rateLimit": {"cost": 1},
                "node": {
                    "id": "card", "isArchived": False,
                    "current": None if self.stage is None else {"name": self.stage},
                    "project": {"id": "board", "field": {"id": "stage", "dataType": "SINGLE_SELECT",
                                "options": [{"id": "coding", "name": "Coding"}]}},
                },
            }})
        if "mutation" in query:
            self.writes.append(variables["input"])
            if "updateProjectV2ItemFieldValue" in query:
                self.stage, mutation = "Coding", "updateProjectV2ItemFieldValue"
            else:
                self.stage, mutation = None, "clearProjectV2ItemFieldValue"
            return Response(200, {}, {"data": {mutation: {"projectV2Item": {"id": "card"}}}})
        empty = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
        card = {"id": "card", "project": {"number": 1, "owner": {"login": "team"}},
                "stage": None if self.stage is None else {"name": self.stage}}
        return Response(200, {}, {"data": {"rateLimit": {"cost": 2}, "nodes": [
            {"id": id_, "parent": None,
             "projectItems": empty | {"nodes": [card]},
             "pullRequests": {"nodes": [{"number": 19, "state": "OPEN",
                                         "repository": {"nameWithOwner": "team/project"}}]}}
            for id_ in variables["ids"]
        ]}})


class GitHubIntegrationTest(TestCase):
    def setUp(self):
        self.repo = "team/project"
        self.github = FakeGitHub()
        self.now = 100
        self.poller = Poller([{"repository": self.repo, "board": 1}], self.github, clock=lambda: self.now)

    def test_rest_link_retry_reuses_the_graphql_details(self):
        rest = self.github.rest

        def read(path, etag, deadline=None):
            if "/issues/7/sub_issues?" in path:
                if self.now == 100:
                    return Response(503, {}, None)
                return Response(200, {}, [
                    {"number": 6, "state": "closed", "repository_url": "https://api.github.com/repos/team/other"},
                ])
            return rest(path, etag, deadline)

        self.github.rest = read
        self.poller.poll()
        self.assertTrue(self.poller.snapshot(self.repo)["issue_details"]["stale"])
        self.now += 3
        self.poller.poll()

        sample = self.poller.snapshot(self.repo)["issue_details"]
        self.assertFalse(sample["stale"])
        self.assertEqual(sample["data"][7]["sub_issues"], [
            {"number": 6, "state": "CLOSED", "repository": {"nameWithOwner": "team/other"}},
        ])
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}])

    def test_demand_comments_are_conditional_and_share_the_poll_budget(self):
        self.poller.poll()
        self.assertFalse(any("/7/comments?" in path for path, _ in self.github.rest_calls))
        before = self.poller.status()["rest"]["counted_last_hour"]
        self.assertEqual(self.poller.comments(self.repo, 7), [{"id": 12, "body": "A comment"}])
        self.assertEqual(self.poller.comments(self.repo, 7), [{"id": 12, "body": "A comment"}])
        self.assertEqual(self.poller.status()["rest"]["counted_last_hour"], before + 1)
        self.assertEqual(self.github.rest_calls[-2:], [
            ("/repos/team/project/issues/7/comments?per_page=100&page=1", None),
            ("/repos/team/project/issues/7/comments?per_page=100&page=1", '"stable"'),
        ])
        self.assertIsNone(self.poller.issue(self.repo, 8))
        row, details = self.poller.issue(self.repo, 9)
        self.assertEqual(row["body"], "Old issue")
        self.assertEqual(details["pull_requests"][0]["number"], 19)

    def test_card_writer_is_repeat_safe_and_only_invalidated_detail_is_polled(self):
        self.poller.poll()
        writer = CardWriter(self.poller.card_field, self.github.graphql)
        writer("card", "stage", "Coding")
        writer("card", "stage", "Coding")
        self.assertEqual(self.github.writes, [{
            "projectId": "board", "itemId": "card", "fieldId": "stage",
            "value": {"singleSelectOptionId": "coding"},
        }])
        revision = self.poller.invalidate_card(self.repo, 7)
        self.now += 3
        self.poller.poll()
        detail = self.poller.snapshot(self.repo)["issue_details"]["data"][7]
        self.assertEqual(detail["cards"][0]["stage"], {"name": "Coding"})
        self.assertEqual(detail["card_revision"], revision)
        self.assertEqual(self.github.graph_calls[-1], {"ids": ["issue"]})
        with self.assertRaises(CardFieldError) as refused:
            writer("card", "stage", "Unknown")
        self.assertIn("Valid options:", str(refused.exception))
        self.assertIn("Coding", str(refused.exception))
        writer("card", "stage", "coding")
        self.assertEqual(self.github.writes[-1]["value"], {"singleSelectOptionId": "coding"})
        options = [{"id": "a", "name": "Coding"}, {"id": "b", "name": "coding"}]
        field = {"id": "stage", "dataType": "SINGLE_SELECT", "options": options}
        node = {"id": "card", "isArchived": False, "current": None, "project": {"id": "board", "field": field}}
        twins = CardWriter(lambda *_: Response(200, {}, {"data": {"node": node}}), self.github.graphql)
        with self.assertRaises(CardFieldError) as ambiguous:
            twins("card", "stage", "CODING")
        self.assertIn("Coding, coding", str(ambiguous.exception))
        writer("card", "stage", None)
        self.assertEqual(self.github.writes[-1], {"projectId": "board", "itemId": "card", "fieldId": "stage"})
        unconfirmed = CardWriter(self.poller.card_field, lambda *_: Response(200, {}, {"data": {}}))
        with self.assertRaises(CardWriteError):
            unconfirmed("card", "stage", "Coding")

    def test_missing_board_option_names_the_refused_status_without_a_mutation(self):
        writer = CardWriter(self.poller.card_field, self.github.graphql)
        for name in ("Blocked", "Waiting", "Held", "Active"):
            with self.assertRaisesRegex(CardFieldError, name):
                writer("card", "status", name)
        self.assertEqual(self.github.writes, [])
