from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.custody import LAUNCH_HOLD_SECONDS
from fleet.orca import OrcaError
from fleet.store import open_project
from fleet.tracking.api import Tracking

from .test_review_rounds import ReviewCase
from .test_rounds import run

MOVED = "8" * 40
ANSWER = "use the saved value"


class ReviewCustodyTest(ReviewCase):
    def answer(self, dispatch, question="q-1"):
        with open_project(self.project.database) as store:
            store._connection.execute("INSERT INTO questions VALUES (?, 1, 'reviewer', ?, NULL, NULL, 1)",
                                      (question, dispatch))
            store._connection.commit()
            return question

    def save_answer(self, question):
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE questions SET answer = ? WHERE id = ?", (ANSWER, question))
            store._connection.commit()

    def kill(self, lease):
        for worker in self.orcas["mac"].workers:
            if worker["dispatchId"] == lease.session.dispatch:
                worker["state"] = "stopped"
        with open_project(self.project.database) as store:
            store._connection.execute("UPDATE leases SET updated_at = ?, harness = NULL WHERE role = 'reviewer'",
                                      (self.clock.now - 100_000,))
            store._connection.commit()

    def interrupted_replacement(self, *, confirmed=True, verdict=False):
        self.green()
        old = self.reviewer()
        if verdict:
            question = self.answer(old.session.dispatch)
            self.assertTrue(self.verdict("FIX")["accepted"])
            self.save_answer(question)
        self.kill(old)
        orca = self.orcas["mac"]

        def interrupt(**launch):
            launch["before_start"]()
            raise OrcaError("connection lost before issue")

        with patch.object(orca, "start_worker", side_effect=interrupt):
            if confirmed:
                self.check()
            else:
                with patch("fleet.loop.run.reviews.stop_confirmed", return_value=True):
                    self.check()
        with open_project(self.project.database) as store:
            attempt = store.review_attempt(1)
        self.assertEqual((attempt.phase, attempt.expected, attempt.dispatch), ("starting", old.session.dispatch, None))
        self.clock.now += 61
        self.assertEqual(self.check()["decisions"], [])
        self.assertEqual(self.reviewer().session, old.session)
        self.clock.now += LAUNCH_HOLD_SECONDS
        return old, attempt.request

    def test_interrupted_replacement_reuses_exit_proof_when_the_old_handle_is_stale(self):
        old, request = self.interrupted_replacement()
        with patch.object(self.orcas["mac"], "stop_target", side_effect=OrcaError("stale", "terminal_handle_stale")):
            self.check()
        new = self.reviewer()
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        self.assertEqual((new.commit, self.ticket().state), (old.commit, "reviewing"))
        self.assertEqual([start["request"] for start in self.reviewers()[1:]], [request])

    def test_interrupted_replacement_leaves_a_live_incumbent_alone(self):
        old, _ = self.interrupted_replacement(confirmed=False)
        self.orcas["mac"].workers[0]["state"] = "ready"
        self.check()
        self.assertEqual(self.reviewer().session, old.session)
        self.assertEqual(self.stopped(old.session.dispatch), [])
        self.assertEqual(len(self.reviewers()), 1)

    def test_unknown_incumbent_raises_one_loop_decision_for_the_request(self):
        old, request = self.interrupted_replacement(confirmed=False)
        api = Tracking({}, None, accounts_database=self.accounts.path)
        with patch.object(self.orcas["mac"], "worker_state", side_effect=OrcaError("unavailable")):
            for _ in range(3):
                self.clock.now += 61
                self.check()
        [flag] = api.read("loop", None, None)["result"]["decisions"]
        self.assertEqual(flag["issue"], old.issue)
        self.assertIn(request, flag["reason"])
        self.assertEqual(self.reviewer().session, old.session)
        self.assertEqual(len(self.reviewers()), 1)
        self.clock.now += 61
        self.check()
        new = self.reviewer().session
        self.assertNotEqual(new, old.session)
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "reviewer", dispatch=new.dispatch, terminal=new.terminal)
        self.assertEqual(self.check()["decisions"], [])
        self.assertEqual(len(self.reviewers()), 2)

    def test_missing_lease_with_exit_proof_replays_the_saved_request(self):
        old, request = self.interrupted_replacement()
        with open_project(self.project.database) as store:
            self.assertTrue(store.delete_lease(1, "reviewer", session=old.session))
        self.check()
        new = self.reviewer()
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        self.assertEqual((new.commit, self.ticket().state), (old.commit, "reviewing"))
        self.assertEqual([call["request"] for call in self.reviewers()[1:]], [request])

    def test_missing_lease_without_exit_proof_keeps_one_request_decision(self):
        old, request = self.interrupted_replacement(confirmed=False)
        with open_project(self.project.database) as store:
            self.assertTrue(store.delete_lease(1, "reviewer", session=old.session))
        api = Tracking({}, None, accounts_database=self.accounts.path)
        with patch.object(self.orcas["mac"], "worker_state", side_effect=OrcaError("unavailable")):
            self.check()
            for _ in range(2):
                self.clock.now += 61
                self.check()
                [flag] = api.read("loop", None, None)["result"]["decisions"]
                self.assertEqual(flag["issue"], old.issue)
                self.assertIn(request, flag["reason"])
        self.assertEqual((self.leases(), len(self.reviewers())), ([], 1))
        self.check()
        self.assertNotEqual(self.reviewer().session, old.session)
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.assertEqual(self.check()["decisions"], [])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds), ("fix", 1))

    def test_interrupted_verdict_replacement_delivers_the_answer_before_settling_once(self):
        old, request = self.interrupted_replacement(verdict=True)
        self.assertEqual((self.ticket().state, self.coders(), self.delivered()), ("reviewing", [], set()))
        self.check()
        successor = self.reviewer()
        self.assertNotEqual(successor.session, old.session)
        self.assertEqual((successor.stage, successor.commit), ("Verdict", old.commit))
        self.assertEqual((self.ticket().state, self.coders()), ("reviewing", []))
        self.clock.now = successor.updated_at
        for _ in range(6):
            self.check()
        self.assertEqual([call["request"] for call in self.reviewers()[1:]], [request])
        self.assertEqual(self.delivered(), {successor.session.terminal})
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.coders())), ("coding", 1, 1))
        self.comment.assert_called_once()

    def hold(self, question=None):
        self.tracking.rows[0]["card"]["stage"] = {"name": "Needs you"}
        with open_project(self.project.database) as store:
            op = store.begin_link(1, question) if question else store.begin_operator_hold(1)
            store.settle_hold(1, op, True)

    def stopped(self, dispatch):
        return [call for verb, call in self.orcas["mac"].calls if verb == "stop_worker" and call.get("dispatch") == dispatch]

    def delivered(self):
        return {call.get("to", call.get("terminal")) for verb, call in self.orcas["mac"].calls
                if verb in ("send_mail", "send_text") and ANSWER in call.get("body", call.get("text", ""))}

    def test_an_answer_saved_before_retirement_keeps_a_live_reviewer_until_it_is_delivered(self):
        self.green()
        lease = self.reviewer()
        question = self.answer(lease.session.dispatch)
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.save_answer(question)
        for _ in range(3):
            self.check()
        self.assertEqual(([held.stage for held in self.leases()], self.coders()), (["Verdict"], []))
        self.assertEqual(self.stopped(lease.session.dispatch), [])
        with open_project(self.project.database) as store:
            store.question_delivered(question, lease.session.dispatch)
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.coders())), ("coding", 1, 1))

    def test_a_dead_reviewer_with_an_undelivered_answer_is_replaced_in_place_and_settles_once(self):
        self.green()
        lease = self.reviewer()
        question = self.answer(lease.session.dispatch)
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.save_answer(question)
        self.kill(lease)
        for _ in range(6):
            self.check()
        first, successor = self.reviewers()
        [terminal] = self.delivered()
        self.assertNotEqual(terminal, lease.session.terminal)
        self.assertEqual(self.orcas["mac"].titles[terminal], successor["title"])
        self.assertEqual((self.ticket().state, self.ticket().fix_rounds, len(self.coders())), ("coding", 1, 1))

    def test_a_resolved_linked_question_hold_lets_a_dead_reviewer_recover(self):
        self.green()
        lease = self.reviewer()
        question = self.answer(lease.session.dispatch)
        self.hold(question)
        self.save_answer(question)
        self.kill(lease)
        for _ in range(3):
            self.check()
        self.assertNotEqual(self.reviewer().session.dispatch, lease.session.dispatch)
        self.assertEqual(self.delivered(), {self.reviewer().session.terminal})

    def test_an_operator_hold_or_an_unanswered_link_keeps_the_dead_reviewer(self):
        for answered, question in ((True, None), (False, "q-2")):
            with self.subTest(answered=answered, question=question):
                self.setUp()
                self.green()
                lease = self.reviewer()
                asked = self.answer(lease.session.dispatch, question or "q-1")
                self.hold(question)
                if answered:
                    self.save_answer(asked)
                self.kill(lease)
                for _ in range(3):
                    self.check()
                self.assertEqual(self.reviewer().session, lease.session)

    def test_a_moved_branch_holds_ui_clearance_with_one_decision(self):
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.push()
        self.remote_head.return_value = MOVED
        self.runs(run(conclusion="success"))
        for _ in range(3):
            result = self.check()
        self.assertEqual(self.ticket().state, "ci_green")
        self.assertEqual([entry["reason"][:30] for entry in result["decisions"]], ["task/a moved from the handed-o"])

    def test_an_unavailable_head_defers_ui_clearance(self):
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.push()
        self.remote_head.side_effect = GitHubError("GitHub is down")
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().blocked, self.leases()), ("ci_green", None, []))

    def test_a_moved_branch_after_a_fix_verdict_starts_no_fix_coder(self):
        self.green()
        self.assertTrue(self.verdict("FIX")["accepted"])
        self.check()
        self.assertEqual(self.ticket().state, "fix")
        self.remote_head.return_value = MOVED
        for _ in range(3):
            result = self.check()
        self.assertEqual((self.coders(), self.ticket().state), ([], "fix"))
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_a_moved_branch_holds_a_dead_reviewer_replacement_with_one_decision_while_leased(self):
        self.green()
        lease = self.reviewer()
        self.kill(lease)
        self.remote_head.return_value = MOVED
        for _ in range(3):
            result = self.check()
        self.assertEqual(self.reviewer().session, lease.session)
        self.assertEqual(len(self.reviewers()), 1)
        self.assertEqual(len(result["decisions"]), 1)
        self.assertIn("moved from the handed-off", result["decisions"][0]["reason"])

    def test_a_branch_moved_during_a_slow_reviewer_start_binds_nothing(self):
        start = self.orcas["mac"].start_worker

        def slow(**launch):
            started = start(**launch)
            self.remote_head.return_value = MOVED
            return started
        self.orcas["mac"].start_worker = slow
        self.green()
        self.assertEqual([lease.role for lease in self.leases()], [])
        with open_project(self.project.database) as store:
            self.assertIsNone(store.review_attempt(1))
        self.assertIn("moved from the handed-off", self.ticket().blocked)
