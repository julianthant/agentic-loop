from unittest.mock import patch

from fleet.loop.mail.registration import forget, register, registration
from fleet.loop.run.questions import admit, mail_job
from fleet.store import DecisionsStore, open_project
from fleet.store.accounts import AccountsStoreError
from tests.loop.run.support import REPO, LoopCase, drain_relays, row

WAITS = {
    "issue": "Waiting on: issue:4",
    "ticket": "Waiting on: ticket:other/repo#3",
    "custody": "Waiting on: custody",
    "ci": "Waiting on: CI run 9",
    "review": "Waiting on: review",
}


def notice(message_id, lease=None, sender="ctx_none"):
    dispatch = lease.session.dispatch if lease is not None else sender
    handle = lease.session.terminal if lease is not None else sender
    return {"id": message_id, "type": "escalation", "subject": "Worker stopped without reporting",
            "body": "Worker stopped without reporting", "from_handle": handle,
            "payload": {"dispatchId": dispatch}}


class IdleStopCase(LoopCase):
    def setUp(self):
        super().setUp()
        self.orca = self.orcas["mac"]
        self.orca.titles["term_operator"] = "orchestrator"
        register(self.accounts, "term_operator")
        self.decisions = DecisionsStore(self.accounts.path)
        self.tracking.rows = []
        self.clock.now = 1_700_000_000

    def live(self, issue, *, blocked=None, step=None, terminal=True):
        self.open_lease(age=60, issue=issue)
        lease = next(row for row in self.leases() if row.issue == issue)
        if terminal:
            self.orca.titles[lease.session.terminal] = "coder"
        if blocked is not None:
            with open_project(self.project.database) as store:
                store.complete_round(REPO, issue, dispatch=lease.session.dispatch, terminal=lease.session.terminal,
                                     branch=f"task/{issue}", worktree=f"/checkout/{issue}", blocked=blocked)
                store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=lease.session)
                with store._transaction():
                    store._connection.execute("UPDATE tickets SET blocked = ? WHERE repository = ? AND issue = ?",
                                              (blocked, REPO, issue))
        if step is not None:
            card = row(issue)
            card["card"]["step"] = {"text": step}
            self.tracking.rows = [item for item in self.tracking.rows if item["number"] != issue] + [card]
        return next(row for row in self.leases() if row.issue == issue)

    def poll(self, *messages):
        self.orca.inbox = list(messages)
        mail_job(self.orca, self.accounts.path, self.logs.append, [self.project], self.tracking,
                 lambda: self.clock.now)()
        drain_relays()

    def sends(self):
        return [fields for name, fields in self.orca.calls if name == "send_mail"]

    def stored(self, message_id):
        return any(decision.message_id == message_id for decision in self.decisions.list_decisions())

    def decision(self, message_id):
        return next(row for row in self.decisions.list_decisions() if row.message_id == message_id)

    def quote(self, message_id, kind, lease):
        question = kind == "question"
        return {"id": message_id, "type": kind,
                "subject": "Worker stopped without reporting" if question else "Merge?",
                "body": "Worker stopped without reporting" if question else "logs quote Worker stopped without reporting",
                "from_handle": lease.session.terminal, "payload": {"dispatchId": lease.session.dispatch}}

    def quiet_orchestrator(self):
        forget(self.accounts, registration(self.accounts))

    def seat(self, lease, *messages):
        self.orca.inbox = list(messages)
        admit(self.orca, self.accounts.path, self.logs.append, [self.project], self.project, lease,
              lambda current: "ran", tracking=self.tracking, clock=lambda: self.clock.now)
        drain_relays()

    def admission(self, lease):
        return admit(self.orca, self.accounts.path, self.logs.append, [self.project], self.project, lease,
                     lambda current: "ran", tracking=self.tracking, clock=lambda: self.clock.now, recovery=True)


class IdleStopTest(IdleStopCase):
    def test_each_wait_on_the_round_or_the_card_is_recorded_and_not_forwarded(self):
        issue = 1
        for kind, text in WAITS.items():
            for surface in ("round", "card"):
                with self.subTest(kind=kind, surface=surface):
                    issue += 1
                    lease = self.live(issue, blocked=text if surface == "round" else None,
                                      step=text if surface == "card" else None)
                    before = len(self.sends())
                    message_id = f"stop-{surface}-{kind}"
                    self.poll(notice(message_id, lease))
                    self.assertEqual(len(self.sends()), before)
                    self.assertTrue(self.stored(message_id))

    def test_questions_other_escalations_failed_reports_and_answers_still_move(self):
        lease = self.live(7, step="Waiting on: review")
        payload = {"dispatchId": lease.session.dispatch}
        question = {"id": "ask-1", "type": "question", "subject": "Which base?", "body": "Which base?",
                    "from_handle": lease.session.terminal, "payload": payload}
        escalation = {"id": "esc-1", "type": "escalation", "subject": "Merge?", "body": "Merge?",
                      "from_handle": lease.session.terminal, "payload": payload}
        failed = {"id": "fail-1", "type": "worker_done", "subject": "failed", "body": "the suite failed",
                  "from_handle": lease.session.terminal, "payload": {**payload, "outcome": "failed"}}
        self.poll(question, escalation, failed, notice("stop-while-asking", lease))
        self.assertEqual(self.sends(), [])
        self.assertEqual({row.message_id: row.kind for row in self.decisions.list_decisions()},
                         {"ask-1": "question", "esc-1": "question", "fail-1": "failed report",
                          "stop-while-asking": "idle stop"})
        self.assertEqual(self.decisions.answer_question("ask-1", "main"), "answered")
        self.poll()
        reply = next(fields for name, fields in self.orca.calls if name == "reply")
        self.assertEqual(reply["message_id"], "ask-1")
        self.assertTrue(reply["body"].endswith("\n\nmain"))

    def test_a_failed_hold_keeps_the_notice_and_does_not_send(self):
        lease = self.live(12, blocked="Waiting on: custody")

        def boom(store, message_id):
            raise AccountsStoreError("Could not access the decision list")

        with patch.object(DecisionsStore, "hold_notice", boom):
            self.poll(notice("hold-fail", lease))
        self.assertEqual(self.sends(), [])
        kept = self.decision("hold-fail")
        self.assertEqual(kept.kind, "stop")
        self.assertIsNone(kept.answer)
        self.assertIsNone(kept.forward_id)
