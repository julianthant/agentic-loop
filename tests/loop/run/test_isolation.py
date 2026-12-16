from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from fleet.loop.mail.registration import register
from fleet.loop import mail
from fleet.loop.run import Project, questions
from fleet.loop.run.questions import admit, mail_job, relay_late_answers
from fleet.store import DecisionsStore, LeaseSession, StoreError, open_project
from fleet.store.accounts import AccountsStoreError
from fleet.store.questions import QuestionLeases
from tests.loop.run.support import ROUTE, AskerCase, drain_relays


def question(id, sender):
    return {"id": id, "type": "question", "subject": "#1: Merge?", "body": "Merge?", "from_handle": sender}


def reply(id, thread, body):
    return {"id": id, "type": "status", "thread_id": thread, "body": body, "from_handle": "term_orchestrator"}


def until(condition, timeout=5):
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        sleep(0.02)
    return condition()


class AskerCustodyTest(AskerCase):
    def setUp(self):
        super().setUp()
        self.orca.titles["term_orchestrator"] = "Operator session"
        register(self.accounts, "term_orchestrator")
        self.poll = mail_job(self.orca, self.accounts.path, self.logs.append, [self.project])

    def replied(self):
        return [call["message_id"] for call in self.calls("reply")]

    def reply_settled(self, message_id):
        return self.replied() == [message_id] and all(
            row.message_id != message_id for row in self.decisions.list_decisions()
        )

    def forget_process(self):
        getattr(mail, "_HELD", {}).clear()

    def test_a_parked_receipt_write_for_one_asker_does_not_delay_another_askers_answer_or_wake(self):
        self.ask(self.second.session.dispatch, "msg_b", forward_id="fwd_b")
        self.orca.inbox = [question("msg_a2", self.first.session.terminal), reply("reply_b", "fwd_b", "Rebase first.")]
        parked, release = self.park_on(DecisionsStore, "receive", lambda store, message_id, *rest, **_: message_id == "msg_a2")
        with ThreadPoolExecutor(2) as executor:
            executor.submit(self.poll)
            self.assertTrue(parked.wait(5))
            self.assertTrue(until(lambda: self.reply_settled("msg_b")))
            _, second = self.leases()
            self.assertEqual(executor.submit(self.admit, second).result(timeout=5), ("ran", ["ctx_old_2"]))
            release.set()

    def test_a_parked_project_lookup_for_one_asker_does_not_delay_another_askers_answer_or_wake(self):
        other = Project("example-org/other-app", self.dir, self.dir / "other.sqlite3", "main", {"mac": "/checkouts/mac"})
        with open_project(other.database) as store:
            store.open_lease(5, "coder", repository=other.repository, stage="Coding",
                             session=LeaseSession("ctx_other", "term_other", "mac", "acct-mac", ROUTE, "normal"))
        self.ask("ctx_other", "msg_o", forward_id="fwd_o")
        self.orca.inbox = [reply("reply_o", "fwd_o", "Go ahead.")]
        parked, release = self.park_on(questions, "open_project", lambda path, *rest, **_: path == self.project.database)
        projects = [self.project, other]
        with ThreadPoolExecutor(2) as executor:
            executor.submit(mail_job(self.orca, self.accounts.path, self.logs.append, projects))
            self.assertTrue(parked.wait(5))
            self.assertTrue(until(lambda: self.reply_settled("msg_o")))
            with open_project(other.database) as store:
                [lease] = store.list_leases()
            wake = executor.submit(admit, self.orca, self.accounts.path, self.logs.append, projects, other, lease,
                                   lambda current: "ran")
            self.assertEqual(wake.result(timeout=5), "ran")
            release.set()

    def test_a_failed_receipt_survives_a_loop_restart(self):
        self.orca.inbox = [question("msg_a2", self.first.session.terminal)]
        with patch.object(DecisionsStore, "receive", side_effect=AccountsStoreError("database is locked")):
            self.poll()
            drain_relays()
        self.forget_process()
        self.poll()
        drain_relays()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], ["msg_a2"])
        self.assertEqual(len(self.calls("send_mail")), 1)

    def test_a_reply_read_while_its_forward_is_being_recorded_is_relayed_once(self):
        self.orca.inbox = [question("msg_b", self.second.session.terminal)]
        parked, release = self.park_on(DecisionsStore, "mark_forwarded", lambda *args, **_: True)
        self.poll()
        self.assertTrue(parked.wait(5))
        [sent] = self.calls("send_mail")
        self.orca.inbox = [reply("reply_b", self.orca.sent[sent["request"]], "Rebase first.")]
        self.poll()
        self.forget_process()
        release.set()
        drain_relays()
        self.poll()
        drain_relays()
        self.poll()
        drain_relays()
        self.assertEqual(self.replied(), ["msg_b"])
        self.assertEqual(self.decisions.list_decisions(), [])

    def test_releasing_one_claim_leaves_another_askers_live_claim(self):
        gate, parked, resume = Event(), Event(), Event()
        self.addCleanup(resume.set)

        def parking(original):
            def held(store, *args):
                if gate.is_set() and not parked.is_set():
                    parked.set()
                    resume.wait(10)
                return original(store, *args)
            return held

        for name in ("release_wake", "release_wakes"):
            if hasattr(QuestionLeases, name):
                self.enterContext(patch.object(QuestionLeases, name, parking(getattr(QuestionLeases, name))))
        effect, settle = Event(), Event()
        self.addCleanup(settle.set)
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(self.admit, self.first, lambda current: gate.set() or "ran")
            self.assertTrue(parked.wait(5))
            second = executor.submit(self.admit, self.second, lambda current: effect.set() or settle.wait(10) and "ran")
            self.assertTrue(effect.wait(5))
            resume.set()
            self.assertEqual(first.result(timeout=5), ("ran", []))
            with open_project(self.project.database) as store:
                self.assertIsNone(store.open_question("ask:b", self.second.session.dispatch))
            settle.set()
            self.assertEqual(second.result(timeout=5), ("ran", []))
        with open_project(self.project.database) as store:
            self.assertTrue(store.open_question("ask:b", self.second.session.dispatch))

    def test_a_question_read_before_publication_stops_its_askers_wake(self):
        self.orca.inbox = [question("msg_a", self.first.session.terminal)]
        parked, release = self.park_on(DecisionsStore, "journal", lambda *args, **_: "msg_a" in repr(args[1:]))
        with ThreadPoolExecutor(2) as executor:
            executor.submit(self.poll)
            self.assertTrue(parked.wait(5))
            wake = executor.submit(self.admit, self.first)
            sleep(0.2)
            release.set()
            self.assertEqual(wake.result(timeout=5), (None, []))

    def test_a_question_from_the_old_terminal_reaches_the_successor(self):
        with open_project(self.project.database) as store:
            store.restart_session(self.first, replace(self.first.session, dispatch="ctx_new_1", terminal="term_new_1"))
            self.assertTrue(store.open_question("msg_old", "term_old_1"))
            self.assertTrue(store.hold_answer("msg_old", "term_old_1", "Yes, merge it."))
        relay_late_answers([self.project], self.orcas, self.logs.append, self.accounts.path)
        drain_relays()
        self.assertEqual([call["to"] for call in self.calls("send_mail")], ["term_new_1"])
        self.assertEqual(self.questions(), {})

    def test_registering_one_question_keeps_another_questions_pre_send_wait(self):
        with open_project(self.project.database) as store:
            store.open_question("ask:q2", self.first.session.dispatch)
        self.orca.inbox = [question("msg_q1", self.first.session.terminal)]
        self.poll()
        drain_relays()
        [sent] = self.calls("send_mail")
        self.orca.inbox = [reply("reply_q1", self.orca.sent[sent["request"]], "Yes.")]
        self.poll()
        drain_relays()
        self.assertEqual(self.replied(), ["msg_q1"])
        self.assertEqual(self.admit(self.leases()[0]), (None, []))

    def test_a_late_answer_whose_settlement_was_lost_is_not_sent_again(self):
        self.late()
        settle, calls = QuestionLeases.settle_late, []

        def lost(store, question, dispatch):
            calls.append(question)
            if len(calls) == 1:
                raise StoreError("database is locked")
            return settle(store, question, dispatch)

        with patch.object(QuestionLeases, "settle_late", lost):
            self.relay_late()
            self.relay_late()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.delivered(), {("term_new_1", "fleet:mail:late:msg_1:ctx_new_1")})
        self.assertEqual(self.questions(), {})

    def test_a_late_answer_goes_to_the_current_successor(self):
        self.late()
        original, moved = questions.relay_each, []

        def replaced_before_the_send(scope, works, *args):
            if scope == str(self.accounts.path) and not moved:
                moved.append(scope)
                with open_project(self.project.database) as store:
                    lease = next(row for row in store.list_leases() if row.issue == 1)
                    store.restart_session(lease, replace(lease.session, dispatch="ctx_newer_1",
                                                         terminal="term_newer_1"))
            return original(scope, works, *args)

        with patch.object(questions, "relay_each", replaced_before_the_send):
            self.relay_late()
        self.assertEqual(moved, [str(self.accounts.path)])
        self.assertEqual(self.sent_to(), ["term_newer_1"])
        self.assertEqual(self.questions(), {})

    def test_a_late_answer_a_recovery_launch_took_is_not_sent(self):
        self.late()
        [successor, _] = self.leases()
        with open_project(self.project.database) as store:
            store.freeze_brief(successor, "fleet:launch:1")
        self.relay_late()
        self.assertEqual(self.sent_to(), [])

    def test_a_delivered_answer_is_not_taken_again_when_its_mail_settlement_replays(self):
        with open_project(self.project.database) as store:
            store.open_question("msg_1", self.first.session.dispatch)
            store.question_delivered("msg_1", self.first.session.dispatch)
            self.assertTrue(store.hold_answer("msg_1", self.first.session.dispatch, "Yes."))
        self.assertEqual(self.questions(), {})
