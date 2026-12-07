from fleet.store import Decision, DecisionsStore, open_project
from tests.loop.run.support import LoopCase, row


class QuestionTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.decisions = DecisionsStore(self.accounts.path)
        self.orca = self.orcas["mac"]

    def ask(self, sender="ctx_old_1", answer=None):
        self.decisions.add(Decision("msg_q", "question", sender, "#1: Merge?", "#1: Merge?", self.clock.now,
                                    forward_id="msg_fwd", answer=answer))

    def answers(self):
        with open_project(self.project.database) as store:
            return store.answers()

    def calls(self, method):
        return [fields for name, fields in self.orca.calls if name == method]

    def test_a_coder_waiting_on_its_question_is_neither_prompted_nor_restarted(self):
        self.open_lease(age=3 * 60 * 60)
        self.ask()
        for _ in range(2):
            self.check()
        self.assertEqual((self.calls("send_text"), self.calls("start_worker")), ([], []))
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))

    def test_a_delivered_answer_refreshes_the_waiting_lease(self):
        self.open_lease(age=3 * 60 * 60)
        self.ask(answer="Yes, merge it.")
        self.check()
        [reply] = self.calls("reply")
        self.assertTrue(reply["body"].endswith("Yes, merge it."))
        [lease] = self.leases()
        self.assertLess(lease.age_seconds, 60)
        self.check()
        self.assertEqual((self.calls("start_worker"), self.leases()[0].restarts), ([], 0))

    def test_an_answer_for_an_ended_session_restarts_it_with_the_answer(self):
        self.open_lease(age=60)
        self.ask(answer="Yes, merge it.")
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.check()
        self.assertEqual(self.answers(), {(1, "coder"): "Yes, merge it."})
        self.check()
        [start] = self.calls("start_worker")
        self.assertIn("Yes, merge it.", start["brief"])
        self.assertIn("fleet track", start["brief"])
        [lease] = self.leases()
        self.assertEqual((lease.restarts, lease.session.dispatch, self.answers()), (1, "ctx_1", {}))
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), self.orca.calls)
