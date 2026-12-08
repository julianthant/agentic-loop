from fleet.loop.mail.registration import register
from fleet.loop.run.questions import mail_job
from fleet.store import DecisionsStore, open_project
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


class IdleStopTest(LoopCase):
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

    def test_a_live_worker_outside_those_waits_is_forwarded(self):
        for reason, step in (("Waiting on: operator", None), (None, "Editing the mail filter")):
            with self.subTest(reason=reason, step=step):
                lease = self.live(2 if reason else 3, blocked=reason, step=step)
                before = len(self.sends())
                self.poll(notice(f"busy-{lease.issue}", lease))
                self.assertEqual(len(self.sends()), before + 1)

    def test_a_failed_card_read_is_not_idle_unless_the_round_says_so(self):
        self.tracking.issues = lambda repo: (_ for _ in ()).throw(RuntimeError("tracking down"))
        waiting = self.live(4, blocked="Waiting on: issue:8", step="Waiting on: issue:8")
        busy = self.live(5, step="Waiting on: issue:8")
        before = len(self.sends())
        self.poll(notice("round-holds", waiting))
        self.assertEqual(len(self.sends()), before)
        self.assertTrue(self.stored("round-holds"))
        self.poll(notice("card-miss", busy))
        self.assertEqual(len(self.sends()), before + 1)

    def test_no_lease_and_a_gone_terminal_each_forward_once(self):
        gone = self.live(6, step="Waiting on: custody", terminal=False)
        before = len(self.sends())
        self.poll(notice("gone-terminal", gone))
        self.assertEqual(len(self.sends()), before + 1)
        self.poll(notice("no-lease", sender="ctx_none"))
        self.assertEqual(len(self.sends()), before + 2)

    def test_one_stop_for_a_dispatch_inside_an_hour_and_another_after_it(self):
        self.clock.now = 1_800_000_000
        before = len(self.sends())
        self.poll(notice("hour-a", sender="ctx_hour"), notice("hour-b", sender="ctx_hour"))
        self.assertEqual(len(self.sends()), before + 1)
        self.assertTrue(self.stored("hour-a"))
        self.assertTrue(self.stored("hour-b"))
        self.clock.now += 3600
        self.poll(notice("hour-c", sender="ctx_hour"))
        self.assertEqual(len(self.sends()), before + 2)

    def test_questions_other_escalations_failed_reports_and_answers_still_move(self):
        lease = self.live(7, step="Waiting on: review")
        payload = {"dispatchId": lease.session.dispatch}
        question = {"id": "ask-1", "type": "question", "subject": "Which base?", "body": "Which base?",
                    "from_handle": lease.session.terminal, "payload": payload}
        escalation = {"id": "esc-1", "type": "escalation", "subject": "Merge?", "body": "Merge?",
                      "from_handle": lease.session.terminal, "payload": payload}
        failed = {"id": "fail-1", "type": "worker_done", "subject": "failed", "body": "the suite failed",
                  "from_handle": lease.session.terminal, "payload": {**payload, "outcome": "failed"}}
        before = len(self.sends())
        self.poll(question, escalation, failed, notice("stop-while-asking", lease))
        self.assertEqual([mail["body"] for mail in self.sends()[before:]],
                         ["Which base?", "Merge?", "the suite failed"])
        self.assertTrue(self.stored("stop-while-asking"))
        forwarded = next(decision for decision in self.decisions.list_decisions() if decision.message_id == "ask-1")
        self.poll({"id": "ans-1", "type": "status", "thread_id": forwarded.forward_id, "body": "main",
                   "from_handle": "term_operator"})
        reply = next(fields for name, fields in self.orca.calls if name == "reply")
        self.assertEqual(reply["message_id"], "ask-1")
        self.assertTrue(reply["body"].endswith("\n\nmain"))
