import unittest

from fleet.tracking.poller import Response
from fleet.tracking.poller.quota import PollUnavailable, Quota

from .test_poller import Clock


class CardScanQuotaTest(unittest.TestCase):
    def test_card_scan_stops_at_its_share_while_issue_details_can_use_the_floor(self):
        clock = Clock()
        quota = Quota(clock, {"graphql": 400}, floor=40)
        reply = Response(200, {}, {"data": {"rateLimit": {"cost": 10}}})
        for _ in range(10):
            quota.request("graphql", "card_scan", lambda: reply)

        with self.assertRaises(PollUnavailable):
            quota.request("graphql", "card_scan", lambda: self.fail("scan exceeded its share"))

        for _ in range(26):
            quota.request("graphql", "issue_details", lambda: reply)
        self.assertEqual(quota.status()["graphql"]["available"], 40)
        for _ in range(2):
            quota.request("graphql", "issue_details", lambda: reply)
            quota.request("graphql", "issue_on_demand", lambda: reply)

        clock.now += 3600
        quota.request("graphql", "card_scan", lambda: reply)
        self.assertEqual(quota.status()["graphql"]["points_last_hour_by_source"], {"card_scan": 10})

    def test_card_scan_preserves_the_floor_when_github_reports_little_headroom(self):
        clock = Clock()
        quota = Quota(clock, None, floor=40)
        reply = Response(
            200,
            {"x-ratelimit-remaining": "49", "x-ratelimit-reset": str(clock.now + 3600)},
            {"data": {"rateLimit": {"cost": 10}}},
        )
        quota.request("graphql", "issue_details", lambda: reply)

        with self.assertRaises(PollUnavailable):
            quota.request("graphql", "card_scan", lambda: self.fail("scan spent the detail floor"))
        self.assertIs(quota.request("graphql", "issue_on_demand", lambda: reply), reply)
