import unittest
from urllib.parse import urlencode

from fleet.tracking.poller import Poller, Response

from .test_poller import PROJECT, Clock, FakeGitHub

REPOSITORY = PROJECT["repository"]
ISSUES = "/repos/sample/first/issues?per_page=100&page=1&state=all&sort=updated&direction=desc"
ITEMS = "/users/sample/projectsV2/2/items?" + urlencode({
    "per_page": 100, "q": "repo:sample/first is:issue",
})
CARD = {"id": "card", "isArchived": False, "project": {"number": 2, "owner": {"login": "sample"}}}


def item(number, updated):
    return {
        "updated_at": updated,
        "archived_at": None,
        "content_type": "Issue",
        "content": {"number": number, "repository_url": "https://api.github.com/repos/sample/first"},
    }


class CardScanTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.github = FakeGitHub()
        self.github.serve("/users/sample", {"type": "User"}, '"owner"')
        self.github.serve(ISSUES, [
            {"number": 1, "node_id": "issue-1", "state": "open", "updated_at": "steady"},
        ], '"steady"')
        self.poller = Poller([PROJECT], self.github, clock=self.clock)
        self.card = None
        self.updated = "initial"
        graphql = self.github.graphql

        def graph(query, variables):
            if "updatedAt" in query:
                self.assertEqual(variables, {"owner": "sample", "board": 2})
                return Response(200, {}, {"data": {"rateLimit": {"cost": 1},
                                                   "owner": {"projectV2": {"updatedAt": self.updated}}}})
            reply = graphql(query, variables)
            for node in reply.data["data"]["nodes"]:
                node["projectItems"]["nodes"] = [self.card] if self.card else []
            return reply

        self.github.graphql = graph

    def scan(self):
        self.clock.now += 30
        self.poller.poll()
        return self.poller.snapshot(REPOSITORY)["issue_details"]["data"][1]["cards"]

    def test_unchanged_board_skips_pages_until_reconciliation(self):
        self.card = CARD
        self.github.serve(ITEMS, [item(1, "2026-12-05T10:00:00Z")], '"baseline"')
        self.assertEqual(self.scan(), [CARD])
        initial_rest_calls = len(self.github.rest_calls)

        self.assertEqual(self.scan(), [CARD])
        self.assertEqual(
            [call for call in self.github.rest_calls[initial_rest_calls:] if "/projectsV2/" in call[0]],
            [],
        )
        status = self.poller.status()
        self.assertEqual(status["graphql"]["points_last_hour_by_source"], {"issue_details": 2, "card_probe": 2})
        self.assertEqual(status["rest"]["points_last_hour_by_source"]["card_scan"], 2)

        self.clock.now += 3600
        self.assertEqual(self.scan(), [CARD])
        self.assertIn((ITEMS, '"baseline"'), self.github.rest_calls)
        self.assertEqual(self.poller.status()["rest"]["points_last_hour_by_source"].get("card_scan", 0), 0)

    def test_failed_scan_retries_the_same_board_timestamp(self):
        self.github.serve(ITEMS, [], '"baseline"')
        self.assertEqual(self.scan(), [])
        self.updated = "changed"
        self.card = CARD
        self.github.replies[ITEMS] = lambda _: Response(503, {}, None)
        self.assertEqual(self.scan(), [])
        self.github.serve(ITEMS, [item(1, "new")], '"new"')
        self.assertEqual(self.scan(), [CARD])

    def test_added_edited_and_removed_cards_refresh_in_one_scan_with_unchanged_issue(self):
        self.github.serve(ITEMS, [], '"baseline"')
        self.assertEqual(self.scan(), [])

        self.card = CARD
        self.github.serve(ITEMS, [item(1, "2026-12-05T10:00:00Z")], '"added"')
        self.updated = "added"
        self.assertEqual(self.scan(), [CARD])

        self.card = CARD | {"step": {"text": "New step"}}
        self.github.serve(ITEMS, [item(1, "2026-12-05T10:00:30Z")], '"edited"')
        self.updated = "edited"
        self.assertEqual(self.scan(), [self.card])

        self.card = None
        self.github.serve(ITEMS, [], '"removed"')
        self.updated = "removed"
        self.assertEqual(self.scan(), [])

    def test_unchanged_first_page_keeps_the_cursor_for_a_changed_second_page(self):
        next_page = ITEMS + "&after=next"
        link = '<https://api.github.com/user/12/projectsV2/2/items?after=next>; rel="next"'
        self.github.replies[ITEMS] = lambda tag: Response(304, {}, None) if tag == '"first"' else Response(
            200, {"ETag": '"first"', "Link": link}, [item(2, "2026-12-05T10:00:00Z")],
        )
        self.github.serve(next_page, [], '"empty page"')
        self.assertEqual(self.scan(), [])

        self.card = CARD
        self.github.serve(next_page, [item(1, "2026-12-05T10:01:00Z")], '"changed page"')
        self.updated = "changed page"
        self.assertEqual(self.scan(), [CARD])
        self.assertIn((next_page, '"empty page"'), self.github.rest_calls)

    def test_large_board_without_timestamps_or_etags_spreads_pages_across_cycles(self):
        self.updated = None
        for index in range(6):
            path = ITEMS + (f"&after={index}" if index else "")
            headers = {"Link": f'<https://api.github.com/items?after={index + 1}>; rel="next"'} if index < 5 else {}
            self.github.replies[path] = lambda _, headers=headers: Response(200, headers, [])

        previous = 0
        for cycle in range(3):
            self.assertEqual(self.scan(), [])
            spent = self.poller.status()["rest"]["points_last_hour_by_source"]["card_scan"]
            self.assertEqual(spent - previous, 3 if cycle == 0 else 2)
            previous = spent

        self.card = CARD
        self.github.serve(ITEMS + "&after=5", [item(1, "new")], '"last"')
        self.updated = "changed"
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.scan(), [CARD])
