from fleet.github.client import GitHubError
from fleet.store import open_project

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

    def test_repeated_reviewer_exits_release_the_lease_and_hold_the_round_for_the_orchestrator(self):
        self.green()
        self.check()
        for _ in range(2):
            self.kill(self.reviewer())
            for _ in range(3):
                self.check()
        self.assertEqual(len(self.reviewers()), 3)
        last = self.reviewer()
        self.kill(last)
        for _ in range(4):
            result = self.check()
        self.assertEqual(len(self.reviewers()), 3)
        self.assertEqual([lease.role for lease in self.leases()], [])
        self.assertIn("exited without a verdict", self.ticket().blocked)
        self.assertTrue(any("exited without a verdict" in decision["reason"] for decision in result["decisions"]))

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
