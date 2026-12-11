from queue import Queue
from threading import Barrier, Event, Lock, Thread
from time import sleep
from unittest.mock import patch

from fleet.loop.mail.registration import forget, register, registration
from fleet.loop.run import questions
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

    def test_a_live_worker_outside_those_waits_is_forwarded(self):
        for reason, step in (("Waiting on: operator", None), (None, "Editing the mail filter")):
            with self.subTest(reason=reason, step=step):
                lease = self.live(2 if reason else 3, blocked=reason, step=step)
                before = len(self.sends())
                self.poll(notice(f"busy-{lease.issue}", lease))
                self.assertEqual(len(self.sends()), before + 1)

    def test_a_stale_send_does_not_clear_registration_for_a_stop_notice(self):
        lease = self.live(1)
        self.orca.fail_next("send_mail", code="terminal_handle_stale")

        self.poll(notice("msg_stop_retry", lease))

        self.assertIsNone(self.decision("msg_stop_retry").forward_id)
        self.assertEqual(registration(self.accounts)["terminal"], "term_operator")
        self.poll()
        first, retry = self.sends()
        self.assertEqual(retry["request"], first["request"])
        self.assertEqual(self.decision("msg_stop_retry").forward_id, self.orca.sent[retry["request"]])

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
        self.poll(notice("hour-d", sender="ctx_hour"))
        self.assertEqual(len(self.sends()), before + 2)
        self.assertEqual(self.decision("hour-d").answer, "held")
        self.assertEqual(self.decision("stop-rate:ctx_hour").received_at, self.clock.now)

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

    def test_a_quoted_phrase_is_forwarded_later_and_a_real_stop_stays_held(self):
        lease = self.live(8, step="Waiting on: review")
        self.poll(self.quote("ask-now", "question", lease), self.quote("esc-now", "escalation", lease),
                  notice("real-now", lease))
        self.assertEqual([mail["body"] for mail in self.sends()], [
            "Worker stopped without reporting", "logs quote Worker stopped without reporting"])
        self.assertEqual(self.decision("ask-now").kind, "question")
        self.assertIsNone(self.decision("ask-now").answer)
        self.assertEqual(self.decision("real-now").kind, "idle stop")
        self.assertEqual(self.decision("real-now").answer, "held")
        self.quiet_orchestrator()
        self.poll(self.quote("ask-later", "question", lease), self.quote("esc-later", "escalation", lease),
                  notice("real-later", lease))
        self.assertEqual(len(self.sends()), 2)
        for message_id in ("ask-later", "esc-later"):
            queued = self.decision(message_id)
            self.assertEqual(queued.kind, "question")
            self.assertIsNone(queued.answer)
            self.assertIsNone(queued.forward_id)
        self.assertEqual(self.decision("real-later").answer, "held")
        register(self.accounts, "term_operator")
        self.poll()
        self.assertEqual([mail["body"] for mail in self.sends()[2:]], [
            "Worker stopped without reporting", "logs quote Worker stopped without reporting"])
        self.assertIsNone(self.decision("real-now").forward_id)
        self.assertIsNone(self.decision("real-later").forward_id)
        self.assertNotIn("reply", [name for name, _fields in self.orca.calls])

    def test_admission_stores_a_card_only_wait_and_overlapping_polls_do_not_forward_it(self):
        lease = self.live(9, step="Waiting on: ci")
        self.seat(lease, notice("card-admit", lease))
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.decision("card-admit").answer, "held")
        phase, started, resume = {"n": 0}, [Event(), Event()], [Event(), Event()]
        real, gate = self.tracking.issues, Lock()

        def issues(repo):
            with gate:
                slot = phase["n"] if phase["n"] < 2 else None
                if slot is not None:
                    started[slot].set()
            if slot is not None:
                self.assertTrue(resume[slot].wait(5))
            return real(repo)

        def overlap(first, second):
            first.start()
            self.assertTrue(started[phase["n"]].wait(5))
            second.start()
            second.join(0.5)
            self.assertEqual(self.sends(), [])
            resume[phase["n"]].set()
            first.join(5)
            second.join(5)
            phase["n"] += 1

        self.tracking.issues = issues
        overlap(Thread(target=lambda: self.poll(notice("overlap-mail", lease))),
                Thread(target=lambda: self.seat(lease)))
        self.assertEqual(self.decision("overlap-mail").answer, "held")
        overlap(Thread(target=lambda: self.seat(lease, notice("overlap-admit", lease))),
                Thread(target=lambda: self.poll()))
        drain_relays()
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.decision("overlap-admit").answer, "held")

    def test_a_deleted_lease_is_forwarded_once_and_a_current_lease_keeps_admission(self):
        gone = self.live(10, step="Waiting on: issue:4")
        with open_project(self.project.database) as store:
            self.assertTrue(store.delete_lease(gone.issue, "coder", session=gone.session))
        self.quiet_orchestrator()
        self.poll(notice("deleted-lease", gone))
        queued = self.decision("deleted-lease")
        self.assertEqual(queued.kind, "stop")
        self.assertIsNone(queued.answer)
        self.assertEqual(self.sends(), [])
        register(self.accounts, "term_operator")
        self.poll()
        self.assertEqual(len(self.sends()), 1)
        self.assertIsNotNone(self.decision("deleted-lease").forward_id)
        current = self.live(11, step="Editing the mail filter")
        token = "stop-admission"
        questions._ACTIVE.add(token)
        try:
            with open_project(self.project.database) as store, store.question_admission():
                store.claim_wake(current, token)
            self.poll(notice("queued-lease", current))
            held = self.decision("queued-lease")
            self.assertEqual(held.kind, "stop")
            self.assertIsNone(held.answer)
            self.assertIsNone(held.forward_id)
            self.assertEqual(len(self.sends()), 1)
        finally:
            questions._ACTIVE.discard(token)
        with open_project(self.project.database) as store:
            store.release_wake(token)
        self.poll()
        self.assertEqual(len(self.sends()), 2)
        self.assertIsNotNone(self.decision("queued-lease").forward_id)

    def test_overlapping_stop_ids_send_once_and_a_failed_receipt_is_reconciled(self):
        pending, barrier, started, resume = Queue(), Barrier(2), Event(), Event()
        pending.put(notice("id-a", sender="ctx_pair"))
        pending.put(notice("id-b", sender="ctx_pair"))
        original_read, original_send = self.orca.read_mail, self.orca.send_mail
        read_lock = Lock()

        def read_mail(*, request):
            with read_lock:
                if request not in self.orca.reads:
                    self.orca.inbox = [pending.get(timeout=5), pending.get(timeout=5)]
                messages = original_read(request=request)
            barrier.wait(5)
            return messages

        def send_mail(**kwargs):
            result = original_send(**kwargs)
            if not started.is_set():
                started.set()
                if not resume.wait(5):
                    raise TimeoutError("parked send was not released")
            return result

        self.orca.read_mail, self.orca.send_mail = read_mail, send_mail

        def run():
            mail_job(self.orca, self.accounts.path, self.logs.append, [self.project], self.tracking,
                     lambda: self.clock.now)()

        threads = [Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        self.assertTrue(started.wait(5))
        sleep(0.5)
        self.assertEqual(len(self.sends()), 1)
        resume.set()
        for thread in threads:
            thread.join(5)
        drain_relays()
        self.assertEqual(len(self.sends()), 1)
        forwarded = [row for row in self.decisions.list_decisions() if row.kind == "stop" and row.forward_id]
        held = [row for row in self.decisions.list_decisions() if row.kind == "idle stop"]
        self.assertEqual(len(forwarded), 1)
        self.assertEqual(len(held), 1)
        self.orca.read_mail, self.orca.send_mail = original_read, original_send
        self.poll(notice("rate-old", sender="ctx_rate"))
        self.assertEqual(len(self.sends()), 2)
        kept = self.decision("rate-old").forward_id
        self.clock.now += 3600
        original = DecisionsStore.commit_stop_send
        calls = {"n": 0}

        def flaky(store, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise AccountsStoreError("Could not access the decision list")
            return original(store, *args, **kwargs)

        with patch.object(DecisionsStore, "commit_stop_send", flaky):
            self.poll(notice("rate-a", sender="ctx_rate"))
        self.assertEqual(len(self.sends()), 3)
        self.assertIsNone(self.decision("rate-a").forward_id)
        self.assertEqual(self.decision("rate-old").forward_id, kept)
        self.poll(notice("rate-b", sender="ctx_rate"))
        self.assertEqual(len(self.sends()), 3)
        self.assertIsNotNone(self.decision("rate-a").forward_id)
        self.assertEqual(self.decision("rate-b").answer, "held")
        self.assertEqual(self.decision("rate-old").forward_id, kept)
        marker = self.decision("stop-rate:ctx_rate")
        self.assertEqual(marker.answer, "held")
        self.assertEqual(marker.received_at, self.clock.now)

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

    def test_an_orchestrator_reply_closes_the_forwarded_stop(self):
        lease = self.live(13, step="Editing the mail filter")
        self.poll(notice("stop-reply", lease))
        forwarded = self.decision("stop-reply")
        self.assertEqual(len(self.sends()), 1)
        self.assertEqual(forwarded.kind, "stop")
        self.assertIsNotNone(forwarded.forward_id)
        self.assertEqual(self.admission(lease), "skipped: operator question is pending")
        self.poll({"id": "ans-stop", "type": "status", "thread_id": forwarded.forward_id, "body": "continue",
                   "from_handle": "term_operator"})
        reply = next(fields for name, fields in self.orca.calls if name == "reply")
        self.assertEqual(reply["message_id"], "stop-reply")
        self.assertTrue(reply["body"].endswith("\n\ncontinue"))
        self.assertFalse(self.stored("stop-reply"))
        current = next(row for row in self.leases() if row.issue == lease.issue)
        self.assertEqual(self.admission(current), "ran")
