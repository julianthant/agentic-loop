from unittest.mock import patch

from fleet.orca import OrcaError
from fleet.orca.adapter import retry_id
from fleet.store import LeaseSession, open_project, seats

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

    def expect_dead_reviewer(self):
        with open_project(self.project.database) as store:
            with store._connection as connection:
                connection.execute("UPDATE review_attempts SET expected = 'dead-dispatch' WHERE issue = 1")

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
        launch, shown = orca.start_worker, orca.worker_state.side_effect
        orca.worker_state.side_effect = lambda dispatch, **kwargs: (
            {"projection": {"liveness": {"verdict": "live"}}} if dispatch == LATE[0] else shown(dispatch, **kwargs))

        def seat_coder_before_admission(**kwargs):
            self.coder()
            return launch(**kwargs)

        with patch.object(orca, "start_worker", side_effect=seat_coder_before_admission):
            self.green()
        self.assertEqual(orca.workers, [])
        self.assertEqual([lease.role for lease in self.leases()], ["coder"])
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder")
        self.clock.now += 61
        self.check()
        [worker] = orca.workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])

    def test_account_refused_before_issue_releases_the_loop_claim(self):
        with patch.object(self.accounts, "admit", return_value=(None, "account held")):
            self.green()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertIsNone(self.attempt())
        self.clock.now += 61
        self.check()
        self.assertEqual(self.reviewer().commit, SHA)

    def test_failed_launch_discovery_does_not_leave_a_claim(self):
        with patch("fleet.loop.run.reviews.reviewer_brief", side_effect=OrcaError("brief unavailable")):
            self.green()
        self.assertEqual(self.orcas["mac"].workers, [])
        self.assertIsNone(self.attempt())
        self.clock.now += 61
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

    def test_a_start_whose_outcome_is_unknown_stays_starting_and_the_round_is_not_held(self):
        with self.lose_first_reply():
            self.green()
        self.expect_dead_reviewer()
        request = self.attempt().request
        with patch("fleet.loop.run.reviews.recover_start", return_value=None):
            self.clock.now += 61
            self.check()
        self.assertEqual((self.attempt().request, self.attempt().phase), (request, "starting"))
        self.assertIsNone(self.ticket().blocked)

    def test_a_start_proven_failed_without_a_terminal_settles_the_attempt(self):
        with self.lose_first_reply():
            self.green()
        self.expect_dead_reviewer()
        with patch("fleet.loop.run.reviews.recover_start", return_value={}), \
                patch("fleet.loop.run.reviews.note_worker_refusal", return_value=True):
            self.clock.now += 61
            self.check()
        self.assertIsNone(self.attempt())

    def test_a_proven_refusal_releases_the_attempt_and_allows_a_new_start(self):
        self.orcas["mac"].fail_next("start_worker")
        self.green()
        self.assertIsNone(self.attempt())
        self.clock.now += 61
        self.check()
        [worker] = self.orcas["mac"].workers
        self.assertEqual(self.reviewer().session.dispatch, worker["dispatchId"])

    def settle_obsolete_start(self, change):
        orca = self.orcas["mac"]
        with self.lose_first_reply():
            self.green()
        attempt = self.attempt()
        self.assertEqual(attempt.phase, "starting")
        [worker] = orca.workers
        [issued] = orca.starts
        dispatch, terminal = worker["dispatchId"], worker["terminal"]
        receipt = {"state": "completed", "method": "orchestration.workerStart", "receipt": {
            "dispatchId": dispatch, "effects": [{"kind": "terminal", "role": "agent", "id": terminal}],
        }}
        change()
        orca.fail_next("stop_worker")
        with patch.object(orca, "call", create=True, return_value=receipt) as lookup:
            self.clock.now += 61
            self.check()
            pending = self.attempt()
            self.assertEqual((pending.request, pending.phase, self.leases(), worker["state"]),
                             (attempt.request, "starting", [], "ready"))
            self.assertIn(dispatch, self.accounts.reservations(seats.unresolved))
            self.clock.now += 61
            self.check()
        self.assertEqual(worker["state"], "stopped")
        self.assertNotIn(dispatch, {lease.session.dispatch for lease in self.leases()})
        self.assertIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(dispatch, self.accounts.reservations(seats.unresolved))
        lookup.assert_any_call("orchestration", "request-show", "--request", retry_id(issued), "--full")
        self.assertEqual([fields for verb, fields in orca.calls if verb == "stop_worker" and fields.get("dispatch") == dispatch],
                         [{"dispatch": dispatch, "terminal": terminal}] * 2)

    def test_a_moved_head_keeps_the_lost_start_until_the_exact_worker_stops(self):
        self.settle_obsolete_start(lambda: setattr(self.remote_head, "return_value", "8" * 40))
        self.assertEqual((self.attempt(), self.leases(), len(self.reviewers())), (None, [], 1))
        self.assertIn("moved from the handed-off", self.ticket().blocked)

    def test_a_changed_run_settles_the_old_worker_before_starting_a_new_one(self):
        self.settle_obsolete_start(lambda: setattr(self.loop, "run_id", "run_rebound"))
        self.clock.now += 61
        self.check()
        old, new = self.orcas["mac"].workers
        self.assertEqual((old["run"], old["state"], new["run"]), ("run_fleet", "stopped", "run_rebound"))
        self.assertEqual(self.reviewer().session.dispatch, new["dispatchId"])

    def test_a_goal_first_start_replays_the_saved_operation_after_a_run_change(self):
        self.loop.machine = self.loop.machine | {"goal_first": ("codex",)}
        orca = self.orcas["mac"]
        start = orca.start_worker

        def launch(**fields):
            return start(**fields) | {"pane": "original_pane", "execution_host": "original_host"}

        with patch.object(orca, "start_worker", side_effect=launch), patch.object(orca, "call", create=True) as call:
            with self.lose_first_reply():
                self.green()
            [old] = orca.workers
            [original] = self.reviewers()
            self.assertEqual(self.attempt().phase, "starting")
            self.loop.run_id = "run_rebound"
            self.clock.now += 61
            self.check()
        original_starts = [fields for fields in self.reviewers() if fields["request"] == original["request"]]
        self.assertTrue(original["goal_first"])
        self.assertTrue(original["operation"])
        self.assertEqual([(fields["run"], fields["operation"]) for fields in original_starts],
                         [("run_fleet", original["operation"])] * 2)
        call.assert_any_call("terminal", "close", "--terminal", old["terminal"])
        self.assertEqual(old["state"], "stopped")
        self.assertNotIn(old["dispatchId"], {lease.session.dispatch for lease in self.leases()})
