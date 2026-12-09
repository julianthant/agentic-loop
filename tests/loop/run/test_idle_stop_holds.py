from dataclasses import replace
from unittest.mock import patch

from fleet.loop.mail.registration import register
from fleet.store import StoreError, open_project
from fleet.store.questions import QuestionLeases
from tests.loop.run.support import row
from tests.loop.run.test_idle_stops import IdleStopCase, notice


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

    def test_a_deferred_stop_closes_its_question_when_the_worker_goes_idle(self):
        lease = self.live(1, step="Editing the mail filter")
        self.quiet_orchestrator()
        self.poll(notice("deferred-idle", lease))
        self.assertEqual(self.sends(), [])
        self.unforwarded("deferred-idle")
        self.assertEqual(self.questions(lease), (set(), {"deferred-idle"}))
        self.wait_on(lease, "Waiting on: review")
        self.poll()
        self.assertEqual(self.sends(), [])
        held = self.decision("deferred-idle")
        self.assertEqual(held.kind, "idle stop")
        self.assertEqual(held.answer, "held")
        self.assertIsNone(held.forward_id)
        self.assertEqual(self.questions(lease), (set(), set()))

    def test_a_failed_close_leaves_the_deferred_stop_unheld_and_unsent(self):
        lease = self.live(2, step="Editing the mail filter")
        self.quiet_orchestrator()
        self.poll(notice("close-fail", lease))
        self.assertEqual(self.sends(), [])
        self.unforwarded("close-fail")
        self.assertEqual(self.questions(lease), (set(), {"close-fail"}))
        register(self.accounts, "term_operator")
        self.wait_on(lease, "Waiting on: ci")

        def boom(_store, _question, _sender):
            raise StoreError("Could not access the decision list")

        with patch.object(QuestionLeases, "question_delivered", boom):
            self.poll()
        self.assertEqual(self.sends(), [])
        self.unforwarded("close-fail")
        self.assertEqual(self.questions(lease), (set(), {"close-fail"}))

    def test_two_deferred_stops_close_the_held_question_and_admission_runs_after_the_reply(self):
        lease = self.live(3, step="Editing the mail filter")
        self.quiet_orchestrator()
        self.poll(notice("burst-a", lease), notice("burst-b", lease))
        self.assertEqual(self.sends(), [])
        self.unforwarded("burst-a")
        self.unforwarded("burst-b")
        self.assertEqual(self.questions(lease), (set(), {"burst-a", "burst-b"}))
        register(self.accounts, "term_operator")
        self.poll()
        self.assertEqual(len(self.sends()), 1)
        rows = [self.decision(message_id) for message_id in ("burst-a", "burst-b")]
        forwarded = [item for item in rows if item.forward_id]
        held = [item for item in rows if item.answer == "held"]
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0].kind, "idle stop")
        self.assertIsNone(held[0].forward_id)
        self.assertEqual(self.questions(lease), (set(), {forwarded[0].message_id}))
        self.poll({"id": "ans-burst", "type": "status", "thread_id": forwarded[0].forward_id, "body": "continue",
                   "from_handle": "term_operator"})
        reply = next(fields for name, fields in self.orca.calls if name == "reply")
        self.assertEqual(reply["message_id"], forwarded[0].message_id)
        self.assertTrue(reply["body"].endswith("\n\ncontinue"))
        self.assertFalse(self.stored(forwarded[0].message_id))
        self.assertEqual(len(self.sends()), 1)
        current = next(item for item in self.leases() if item.issue == lease.issue)
        self.assertEqual(self.admission(current), "ran")
        self.assertEqual(self.questions(current), (set(), set()))

    def test_a_replaced_dispatch_hold_clears_the_successor_and_admission_runs(self):
        former = self.live(4, step="Editing the mail filter")
        successor = replace(former.session, dispatch="ctx_next_4", terminal="term_next_4")
        with open_project(self.project.database) as store:
            store.replace_session(former.issue, "coder", successor, previously=former.session, log="handed_off")
        current = next(item for item in self.leases() if item.issue == former.issue)
        self.assertEqual((current.session.dispatch, current.session.terminal), ("ctx_next_4", "term_next_4"))
        self.orca.titles[successor.terminal] = "coder"
        self.quiet_orchestrator()
        self.poll(notice("prior-a", former), notice("prior-b", former))
        self.assertEqual(self.sends(), [])
        self.unforwarded("prior-a")
        self.unforwarded("prior-b")
        self.assertEqual(self.filed(former.issue), {"prior-a", "prior-b"})
        register(self.accounts, "term_operator")
        self.poll()
        self.assertEqual(len(self.sends()), 1)
        rows = [self.decision(message_id) for message_id in ("prior-a", "prior-b")]
        forwarded = [item for item in rows if item.forward_id]
        held = [item for item in rows if item.answer == "held"]
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0].kind, "idle stop")
        self.assertIsNone(held[0].forward_id)
        self.assertEqual(self.filed(former.issue), {forwarded[0].message_id})
        current = next(item for item in self.leases() if item.issue == former.issue)
        self.assertNotIn(held[0].message_id, self.questions(current)[1])
        self.poll({"id": "ans-prior", "type": "status", "thread_id": forwarded[0].forward_id, "body": "continue",
                   "from_handle": "term_operator"})
        reply = next(fields for name, fields in self.orca.calls if name == "reply")
        self.assertEqual(reply["message_id"], forwarded[0].message_id)
        self.assertTrue(reply["body"].endswith("\n\ncontinue"))
        self.assertFalse(self.stored(forwarded[0].message_id))
        self.assertEqual(len(self.sends()), 1)
        current = next(item for item in self.leases() if item.issue == former.issue)
        self.assertEqual(self.filed(former.issue), set())
        self.assertEqual(self.questions(current), (set(), set()))
        self.assertEqual(self.admission(current), "ran")
