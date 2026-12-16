from unittest.mock import patch

from fleet.store import open_project

from . import test_review_custody
from .test_review_rounds import ReviewCase
from .test_rounds import SHA

GIVEN_UP = f"3 reviewers for {SHA[:7]} exited without a verdict"


class ReviewerLimitTest(ReviewCase):
    kill = test_review_custody.ReviewCustodyTest.kill

    def attempt(self):
        with open_project(self.project.database) as store:
            return store.review_attempt(1)

    def third_reviewer(self):
        self.green()
        for _ in range(2):
            self.kill(self.reviewer())
            for _ in range(3):
                self.check()
        self.assertEqual((len(self.reviewers()), self.reviewer().restarts), (3, 2))
        return self.reviewer()

    def test_the_third_exit_without_a_verdict_releases_the_lease_and_asks_the_orchestrator(self):
        self.kill(self.third_reviewer())
        for _ in range(4):
            result = self.check()
        self.assertEqual((len(self.reviewers()), self.leases(), self.attempt()), (3, [], None))
        self.assertIn(GIVEN_UP, self.ticket().blocked)
        self.assertTrue(any(GIVEN_UP in decision["reason"] for decision in result["decisions"]))

    def test_the_limit_is_reached_without_a_free_seat(self):
        self.kill(self.third_reviewer())
        with patch("fleet.loop.run.reviews.pick", return_value="waiting: no free seat"):
            for _ in range(2):
                self.check()
        self.assertEqual(self.leases(), [])
        self.assertIn(GIVEN_UP, self.ticket().blocked)

    def test_an_unproven_third_exit_keeps_the_lease_and_the_round_open(self):
        last = self.third_reviewer()
        self.kill(last)
        worker = self.orcas["mac"].workers[-1]
        worker["state"] = "ready"
        with patch("fleet.loop.run.review_custody.stop_confirmed", return_value=False):
            for _ in range(3):
                self.check()
        self.assertEqual([lease.session for lease in self.leases()], [last.session])
        self.assertEqual((len(self.reviewers()), self.ticket().blocked), (3, None))
        worker["state"] = "stopped"
        for _ in range(2):
            self.check()
        self.assertEqual(self.leases(), [])
        self.assertIn(GIVEN_UP, self.ticket().blocked)

    def test_a_recorded_verdict_is_never_given_up(self):
        last = self.third_reviewer()
        state = self.ticket()
        self.assertTrue(self.verdict("PUSH")["accepted"])
        with open_project(self.project.database) as store:
            self.assertFalse(store.give_up_review(state, last.session, "gave up"))
        self.assertIsNone(self.ticket().blocked)
        self.assertEqual([lease.session for lease in self.leases()], [last.session])
