from unittest.mock import patch

from fleet.store import Decision, StoreError, open_project
from fleet.store.questions import QuestionLeases
from tests.loop.run.support import row
from tests.loop.run.test_idle_stops import IdleStopCase


class HeldStopQuestionTest(IdleStopCase):
    def questions(self, lease):
        with open_project(self.project.database) as store:
            return store.question_ids(lease)

    def filed(self, issue):
        with open_project(self.project.database) as store:
            return {row["id"] for row in store._connection.execute(
                "SELECT id FROM questions WHERE issue = ? AND answer IS NULL", (issue,))}

    def unforwarded(self, message_id):
        decision = self.decision(message_id)
        self.assertEqual(decision.kind, "stop")
        self.assertIsNone(decision.answer)
        self.assertIsNone(decision.forward_id)
        return decision

    def wait_on(self, lease, text):
        card = row(lease.issue)
        card["card"]["step"] = {"text": text}
        self.tracking.rows = [item for item in self.tracking.rows if item["number"] != lease.issue] + [card]

    def defer(self, lease, message_id):
        self.decisions.add(Decision(message_id, "stop", lease.session.dispatch, "Worker stopped without reporting",
                                    "Worker stopped without reporting", self.clock.now))
        with open_project(self.project.database) as store:
            store.open_question(message_id, lease.session.dispatch)
        self.assertEqual(self.questions(lease), (set(), {message_id}))

    def test_a_deferred_stop_is_held_and_its_question_closed_while_the_worker_is_busy(self):
        lease = self.live(1, step="Editing the mail filter")
        self.defer(lease, "deferred-busy")
        self.poll()
        self.assertEqual(self.sends(), [])
        held = self.decision("deferred-busy")
        self.assertEqual((held.kind, held.answer), ("idle stop", "held"))
        self.assertEqual(self.questions(lease), (set(), set()))

    def test_a_failed_close_leaves_the_deferred_stop_unheld_and_unsent(self):
        lease = self.live(2, step="Editing the mail filter")
        self.defer(lease, "close-fail")

        def boom(_store, _question, _sender):
            raise StoreError("Could not access the decision list")

        with patch.object(QuestionLeases, "question_delivered", boom):
            self.poll()
        self.assertEqual(self.sends(), [])
        self.unforwarded("close-fail")
        self.assertEqual(self.questions(lease), (set(), {"close-fail"}))
