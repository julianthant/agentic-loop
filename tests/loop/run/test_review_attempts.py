from unittest.mock import patch

from fleet.cli.track import TrackingError, api
from fleet.orca import OrcaError
from fleet.store import LeaseSession, open_project

from .support import REPO, ROUTE
from .test_review_rounds import ReviewCase
from .test_rounds import SHA

LATE = ("ctx_late", "term_late")
NEXT = "2" * 40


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

    def test_a_lost_launch_reply_holds_the_attempt_and_the_next_tick_binds_that_worker(self):
        with self.lose_first_reply():
            self.green()
            self.assertEqual((self.attempt().owner, self.attempt().phase, self.leases()), ("loop", "claimed", []))
            self.coder()
            self.assertFalse(self.claim(LATE)["admitted"])
            with open_project(self.project.database) as store:
                store.delete_lease(1, "coder")
            self.clock.now += 600
            self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])
        self.assertEqual((self.attempt().phase, self.attempt().dispatch), ("bound", worker["dispatchId"]))

    def test_a_proven_refusal_releases_only_its_own_attempt(self):
        self.orcas["mac"].fail_next("start_worker")
        self.green()
        self.assertIsNone(self.attempt())
        self.coder()
        self.assertTrue(self.claim(LATE)["admitted"])
        self.assertEqual(self.claim(LATE, request="fleet:other", action="unclaim"), {"released": False})
        self.assertEqual(self.attempt().request, "fleet:coder-review")

    def test_a_successor_coder_adopts_the_claim_its_replaced_predecessor_left(self):
        self.assertTrue(self.claim()["admitted"])
        successor = LeaseSession("ctx_next", "term_next", "mac", "acct-mac", ROUTE, "normal")
        with open_project(self.project.database) as store:
            store.replace_session(1, "coder", successor)
        reply = self.claim(("ctx_next", "term_next"), request="fleet:successor-review")
        self.assertEqual((reply["admitted"], reply["attempt"]["request"]), (True, "fleet:coder-review"))
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.assertEqual(self.attempt().request, "fleet:coder-review")

    def test_a_delayed_claimant_cannot_bind_or_displace_the_current_attempt(self):
        self.assertTrue(self.claim()["admitted"])
        self.assertFalse(self.claim(request="fleet:older-review", commit=NEXT)["admitted"])
        session = {"dispatch": "ctx_r", "terminal": "term_r", "host": "mac", "account": "acct-mac", "route": ROUTE,
                   "tier": "normal"}
        with patch.dict("os.environ", {"FLEET_API_URL": self.url}), self.assertRaisesRegex(TrackingError, "no longer"):
            api("leases", {"action": "open", "role": "reviewer", "stage": "Reviewing", "commit": SHA,
                           "session": session, "attempt": "fleet:older-review"}, repo=REPO, number=1)
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])

    def test_a_released_proven_refusal_lets_the_coder_hand_off(self):
        self.assertTrue(self.claim()["admitted"])
        self.assertEqual(self.claim(action="unclaim"), {"released": True})
        self.push()
        self.assertEqual(self.ticket().state, "ci_pending")
