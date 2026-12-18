from fleet.loop.mail.registration import forget, registration
from fleet.store import Decision
from tests.loop.run.support import REPO, row
from tests.loop.run.test_idle_stops import IdleStopCase, notice


def question(message_id, lease, body="Which base should the branch use?"):
    return {"id": message_id, "type": "question", "subject": "Base?", "body": body,
            "from_handle": lease.session.terminal, "payload": {"dispatchId": lease.session.dispatch}}


def failed_report(message_id, lease):
    return {"id": message_id, "type": "worker_done", "subject": "Could not finish", "body": "The build broke",
            "from_handle": lease.session.terminal,
            "payload": {"dispatchId": lease.session.dispatch, "outcome": "failed"}}


class NoOrchestratorTest(IdleStopCase):
    def replies(self):
        return [fields for name, fields in self.orca.calls if name == "reply"]

    def test_a_question_is_listed_with_its_text_and_sent_to_no_session(self):
        lease = self.live(2)
        self.tracking.rows = [row(2)]
        self.poll(question("q-listed", lease))
        listed = self.decision("q-listed")
        self.assertEqual((listed.kind, listed.body), ("question", "Which base should the branch use?"))
        self.assertIsNone(listed.forward_id)
        self.assertEqual(self.sends(), [])

    def test_mail_behaves_the_same_with_no_orchestrator_registered(self):
        forget(self.accounts, registration(self.accounts))
        lease = self.live(2)
        self.tracking.rows = [row(2)]
        self.poll(question("q-alone", lease))
        self.assertTrue(self.stored("q-alone"))
        self.assertEqual(self.sends(), [])
        self.assertFalse([line for line in self.logs if "orchestrator" in line])

    def test_an_operator_answer_is_relayed_to_the_asker_and_leaves_the_list(self):
        lease = self.live(2)
        self.tracking.rows = [row(2)]
        self.poll(question("q-answer", lease))
        self.assertEqual(self.decisions.answer_question("q-answer", "Use main"), "answered")
        self.poll()
        [reply] = self.replies()
        self.assertEqual(reply["message_id"], "q-answer")
        self.assertTrue(reply["body"].startswith("The operator's answer"))
        self.assertTrue(reply["body"].endswith("\n\nUse main"))
        self.assertFalse(self.stored("q-answer"))
        self.assertEqual(self.sends(), [])

    def test_a_failed_report_is_listed_as_a_notice_and_sent_to_no_session(self):
        lease = self.live(2)
        self.tracking.rows = [row(2)]
        self.poll(failed_report("done-failed", lease))
        self.assertEqual(self.decision("done-failed").kind, "failed report")
        self.assertEqual(self.sends(), [])

    def test_a_stop_notice_from_a_busy_worker_is_held_as_a_notice_and_sent_to_no_session(self):
        lease = self.live(3, step="Editing the mail filter")
        self.poll(notice("stop-busy", lease))
        held = self.decision("stop-busy")
        self.assertEqual((held.kind, held.answer), ("idle stop", "held"))
        self.assertEqual(self.sends(), [])

    def test_a_threaded_status_is_dropped_while_a_question_is_listed(self):
        lease = self.live(2)
        self.tracking.rows = [row(2)]
        self.poll(question("q-open", lease))
        self.poll({"id": "status-1", "type": "status", "subject": "", "body": "noise", "thread_id": "elsewhere",
                   "from_handle": "term_other", "payload": {}})
        self.assertEqual(self.decisions.journaled(), [])
        self.assertTrue(self.stored("q-open"))

    def test_a_failed_report_for_a_closed_ticket_is_settled_though_never_forwarded(self):
        lease = self.live(5)
        self.tracking.rows = [row(5)]
        self.poll(failed_report("done-closed", lease))
        self.tracking.rows = [row(5) | {"state": "closed"}]
        self.poll()
        self.assertFalse(self.stored("done-closed"))
        self.assertTrue([line for line in self.logs if "done-closed: settled: ticket #5 is closed" in line])

    def test_a_loop_item_for_a_closed_ticket_is_settled(self):
        self.tracking.rows = [row(6) | {"state": "closed"}]
        for message_id, kind, sender in ((f"{REPO}#6:custody:ci:1:1", "custody", REPO),
                                         (f"{REPO}#6:6:restart-mail-skips:x", "stuck", f"{REPO}#6")):
            self.decisions.add(Decision(message_id, kind, sender, "#6 waits", "body", self.clock.now))
        self.decisions.add(Decision(f"{REPO}:pull", "pull", REPO, "Pull blocked", "body", self.clock.now))
        self.poll()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], [f"{REPO}:pull"])

    def test_a_problem_the_loop_raises_about_a_closed_ticket_stays_listed(self):
        self.tracking.rows = [row(6) | {"state": "closed"}]
        for condition, reason in (("landing", "Issue #6 is closed but PR #9 is open"), ("cleanup", "cleanup failed")):
            self.decisions.add(Decision(f"{REPO}#6:normal:{condition}:1", "stuck", REPO, f"#6 {reason}", "url",
                                        self.clock.now))
        self.poll()
        self.poll()
        self.assertEqual(len(self.decisions.list_decisions()), 2)
        self.assertFalse([line for line in self.logs if "settled" in line])
