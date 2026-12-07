from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project

from .support import REPO, ROUTE
from .test_review_rounds import ReviewCase
from .test_rounds import SHA

LATE = ("ctx_late", "term_late")


class ReviewAttemptTest(ReviewCase):
    def attempt(self):
        with open_project(self.project.database) as store:
            return store.review_attempt(1)

    def coder(self, owner=LATE):
        session = LeaseSession(*owner, "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Reviewing", session=session)
        return session

    def lose_first_reply(self):
        orca, original, lost = self.orcas["mac"], self.orcas["mac"].start_worker, []

        def start(**launch):
            started = original(**launch)
            if not lost:
                lost.append(started)
                raise OrcaError("start_worker failed: reply lost")
            return started
        return patch.object(orca, "start_worker", side_effect=start)

    def test_a_coder_seated_before_start_admission_fences_the_loop_reviewer(self):
        orca = self.orcas["mac"]
        launch = orca.start_worker

        def seat_coder_before_admission(**kwargs):
            self.coder()
            return launch(**kwargs)

        with patch.object(orca, "start_worker", side_effect=seat_coder_before_admission):
            self.green()
        self.assertEqual(orca.workers, [])
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.clock.now += 600
        self.check()
        [worker] = orca.workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])

    def test_account_refused_before_issue_releases_the_loop_claim(self):
        with patch.object(self.accounts, "admit", return_value=(None, "account held")):
            self.green()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertIsNone(self.attempt())
        self.clock.now += 600
        self.check()
        self.assertEqual(self.reviewer().commit, SHA)

    def test_failed_launch_discovery_does_not_leave_a_claim(self):
        with patch("fleet.loop.run.reviews.reviewer_brief", side_effect=OrcaError("brief unavailable")):
            self.green()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertIsNone(self.attempt())
        self.clock.now += 600
        self.check()
        self.assertEqual(self.reviewer().commit, SHA)

    def test_a_lost_launch_reply_holds_the_attempt_and_the_next_tick_binds_that_worker(self):
        with self.lose_first_reply():
            self.green()
            self.assertEqual((self.attempt().owner, self.attempt().phase, self.leases()), ("loop", "starting", []))
            request = self.attempt().request
            self.coder()
            self.check()
            self.assertEqual(self.attempt().request, request)
            self.assertEqual(len(self.reviewers()), 1)
            with open_project(self.project.database) as store:
                store.delete_lease(1, "coder")
            self.clock.now += 600
            self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])
        self.assertEqual((self.attempt().phase, self.attempt().dispatch), ("bound", worker["dispatchId"]))

    def test_a_proven_refusal_releases_the_attempt_and_allows_a_new_start(self):
        self.orcas["mac"].fail_next("start_worker")
        self.green()
        self.assertIsNone(self.attempt())
        self.clock.now += 600
        self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])
