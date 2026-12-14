from unittest import TestCase
from unittest.mock import patch

from fleet.cli.ticket import TicketRefused, milestones
from fleet.tracking.poller import Poller
from tests.tracking.api import test_api
from tests.tracking.poller.test_poller import Clock, FakeGitHub

REPO = "team/project"


class BudgetTest(TestCase):
    setUp = test_api.TrackingHTTPTest.setUp
    request = test_api.TrackingHTTPTest.request

    def test_exhausted_reads_identify_the_budget_and_first_paid_call_expiry(self):
        clock = Clock()
        projects = [{"repository": repo, "board": 1} for repo in self.tracking.projects]
        poller = Poller(projects, FakeGitHub(), clock=clock, hourly_limits={"rest": 2})
        self.tracking.poller = poller
        poller.comments(REPO, 1)
        clock.now += 10
        poller.comments(REPO, 1)  # 304
        poller.comments(REPO, 2)
        clock.now += 3590
        poller.comments(REPO, 3)
        poller.poll()
        self.assertEqual(poller.status()["rest"]["retry_at"], 13610)
        for route in ("issues&number=8", "issue-lookup&number=9", "runs&sha=" + "a" * 40,
                      "milestones", "jobs&number=1"):
            with self.subTest(route=route):
                name, _, params = route.partition("&")
                status, body = self.request(f"/api/{name}?repo={REPO}" + (f"&{params}" if params else ""))
                self.assertEqual(status, 503)
                self.assertEqual((body["budget"], body["retry_at"]), ("rest", 13610))
                self.assertRegex(body["error"], "rest.*retry_at.*13610")
                if name in {"runs", "milestones", "jobs"}:
                    self.assertTrue(body["stale"])
                    self.assertIsNone(body["data"])
                    self.assertIsNone(body["last_good_at"])
                    self.assertIsNone(body["age_seconds"])
        with patch.dict("os.environ", {"FLEET_API_URL": self.url}), self.assertRaisesRegex(
                TicketRefused, "rest.*retry_at.*13610"):
            milestones(REPO)
        clock.now += 10
        self.assertEqual(poller.comments(REPO, 4), [])
