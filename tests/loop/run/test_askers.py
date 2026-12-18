from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from time import monotonic, sleep
from unittest.mock import patch

from fleet.loop.mail import check_mail
from fleet.loop.run import questions
from fleet.loop.run.questions import admit, mail_job, relay_late_answers
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, StoreError, open_project
from fleet.store.accounts import AccountsStoreError
from fleet.store.questions import QuestionLeases
from tests.loop.run.support import AskerCase, drain_relays


class AskerIsolationTest(AskerCase):
    def test_a_parked_reply_for_one_asker_does_not_delay_another_askers_reply_or_wake(self):
        self.ask(f"dispatch:{self.first.session.dispatch}", "msg_a", answer="Yes, merge it.")
        self.ask(self.second.session.dispatch, "msg_b", answer="Rebase first.")
        parked, release = self.park("reply", lambda message_id, body, **_: message_id == "msg_a")
        poll = mail_job(self.orca, self.accounts.path, self.logs.append, [self.project])
        with ThreadPoolExecutor(2) as executor:
            executor.submit(poll).result(timeout=5)
            self.assertTrue(parked.is_set())
            self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], ["msg_a"])
            _, second = self.leases()
            self.assertEqual(executor.submit(self.admit, second).result(timeout=5), ("ran", ["ctx_old_2"]))
            first, _ = self.leases()
            self.assertEqual(executor.submit(self.admit, first).result(timeout=5), (None, []))
            release.set()
        deadline = monotonic() + 5
        while self.decisions.list_decisions() and monotonic() < deadline:
            poll()
            sleep(0.05)
        self.assertEqual(self.decisions.list_decisions(), [])

    def test_a_parked_late_answer_for_one_asker_does_not_delay_another_askers(self):
        with open_project(self.project.database) as store:
            for lease in (self.first, self.second):
                store.hold_answer(f"msg_{lease.issue}", lease.session.dispatch, f"Answer {lease.issue}.")
                store.restart_session(lease, replace(lease.session, dispatch=f"ctx_new_{lease.issue}",
                                                     terminal=f"term_new_{lease.issue}"))
        parked, release = self.park("send_mail", lambda **fields: fields["to"] == "term_new_1")
        relay_late_answers([self.project], self.orcas, self.logs.append, self.accounts.path)
        self.assertTrue(parked.is_set())
        self.assertEqual(self.questions(), {"msg_1": "ctx_old_1"})
        self.assertEqual([call["to"] for call in self.calls("send_mail")], ["term_new_2"])
        release.set()

    def test_a_relay_skips_mail_settled_after_it_was_listed(self):
        self.ask(self.first.session.dispatch, "msg_a", answer="Yes, merge it.")

        def settled_first(works):
            check_mail(self.orca, self.decisions, self.logs.append)
            return {asker for asker, work in works.items() if not work()}

        check_mail(self.orca, self.decisions, self.logs.append, relay=settled_first)
        self.assertEqual([reply["message_id"] for reply in self.calls("reply")], ["msg_a"])

    def test_a_persistent_receipt_failure_for_one_asker_does_not_stop_new_mail_for_another(self):
        self.ask(f"dispatch:{self.first.session.dispatch}", "msg_a", forward_id="fwd_a")
        self.ask(self.second.session.dispatch, "msg_b", forward_id="fwd_b")
        receive = DecisionsStore.receive

        def failing(store, message_id, decision=None, **fields):
            if decision is not None and decision.sender == self.first.session.terminal:
                raise AccountsStoreError("database is locked")
            return receive(store, message_id, decision, **fields)

        poll = mail_job(self.orca, self.accounts.path, self.logs.append, [self.project])
        with patch.object(DecisionsStore, "receive", failing):
            self.orca.inbox = [{"id": "msg_a2", "type": "question", "subject": "#1: Again?", "body": "Again?",
                                "from_handle": self.first.session.terminal}]
            poll()
            self.assertTrue(self.decisions.answer_question("msg_a", "Yes, merge it.") == "answered")
            self.orca.inbox = [{"id": "reply_b", "type": "status", "thread_id": "fwd_b", "body": "Rebase first.",
                                "from_handle": "term_orchestrator"}]
            poll()
        self.assertEqual([reply["message_id"] for reply in self.calls("reply")], ["msg_b"])
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], ["msg_a"])
        self.assertEqual(self.admit(self.leases()[0]), (None, []))
        poll()
        self.assertEqual(sorted(decision.message_id for decision in self.decisions.list_decisions()), ["msg_a2"])

    def test_a_question_read_after_the_claim_stops_the_wake(self):
        original = QuestionLeases.claim_wake

        def claim_then_read(store, lease, token):
            original(store, lease, token)
            self.ask(lease.session.terminal, "msg_late")

        with patch.object(QuestionLeases, "claim_wake", claim_then_read):
            self.assertEqual(self.admit(self.first), (None, []))
        self.decisions.resolve("msg_late")
        self.assertEqual(self.admit(self.first), ("ran", ["ctx_old_1"]))

    def test_a_question_from_a_replaced_session_reaches_the_successor(self):
        with open_project(self.project.database) as store:
            store.restart_session(self.first, replace(self.first.session, dispatch="ctx_new_1", terminal="term_new_1"))
            self.assertTrue(store.open_question("msg_old", "dispatch:ctx_old_1"))
            self.assertTrue(store.hold_answer("msg_old", "dispatch:ctx_old_1", "Yes, merge it."))
        relay_late_answers([self.project], self.orcas, self.logs.append, self.accounts.path)
        drain_relays()
        [sent] = self.calls("send_mail")
        self.assertEqual(sent["to"], "term_new_1")
        self.assertEqual(self.questions(), {})

    def test_a_failed_claim_release_does_not_hold_the_asker(self):
        release, calls = QuestionLeases.release_wake, []

        def flaky(store, token):
            calls.append(token)
            if len(calls) == 1:
                raise StoreError("database is locked")
            return release(store, token)

        with patch.object(QuestionLeases, "release_wake", flaky):
            self.assertEqual(self.admit(self.first), ("ran", ["ctx_old_1"]))
        self.assertEqual(len(calls), 1)
        with open_project(self.project.database) as store:
            self.assertFalse(store.wake_in_progress(self.first.session.dispatch, set()))
        self.assertEqual(self.admit(self.leases()[0]), ("ran", ["ctx_old_1"]))
        with open_project(self.project.database) as store:
            self.assertTrue(store.open_question("msg_q", self.first.session.terminal, set()))
            self.assertEqual(store._connection.execute("SELECT COUNT(*) FROM question_claims").fetchone()[0], 0)

    def test_a_provisional_ask_clears_on_its_real_question_or_after_delivery_and_expires_unsent(self):
        now = [1000.0]
        with open_project(self.project.database, clock=lambda: now[0]) as store:
            store.open_question("ask:sent", "ctx_old_1")
            store.open_question("msg_sent", "dispatch:ctx_old_1")
            store.rename_question("ask:sent", "msg_sent")
            store.open_question("ask:relayed", "ctx_old_2")
            store.question_delivered("msg_relayed", "ctx_old_2")
            store.rename_question("ask:relayed", "msg_relayed")
            self.assertEqual(self.questions(), {"msg_sent": "ctx_old_1"})
            store.drop_question("msg_sent")
            store.open_question("ask:lost", "ctx_old_1")
            self.assertEqual(store.waiting_dispatches(), {"ctx_old_1"})
            now[0] += 11 * 60
            self.assertEqual(store.waiting_dispatches(), set())


class RestartMailTest(AskerCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(questions._SKIPS.clear)
        self.addCleanup(questions._SLOW_RELAYS.clear)
        self.ask(self.first.session.dispatch, "msg_a", answer="Yes, merge it.")

    def recover(self):
        ran, (lease, _) = [], self.leases()
        result = admit(self.orca, self.accounts.path, self.logs.append, [self.project], self.project, lease,
                       lambda current: ran.append(current.session.dispatch) or "ran", accounts=None, recovery=True)
        return result, ran

    def flags(self):
        return [decision for decision in self.decisions.list_decisions() if decision.kind == "stuck"]

    def test_a_restart_waits_for_a_relay_slower_than_the_loop_wait(self):
        reply = self.orca.reply

        def slow(*args, **kwargs):
            sleep(0.3)
            return reply(*args, **kwargs)

        with patch.object(questions, "RELAY_WAIT", 0.05), patch.object(self.orca, "reply", slow):
            self.assertEqual(self.recover(), ("skipped: lease changed before admission", []))
        self.assertEqual(len(self.calls("reply")), 1)
        self.assertEqual(self.recover(), ("ran", ["ctx_old_1"]))
        self.assertEqual(self.flags(), [])

    def test_a_restart_skipped_for_a_running_relay_retries_with_that_relays_result(self):
        parked, release = self.park("reply", lambda *args, **kwargs: True)
        with patch.object(questions, "RECOVERY_WAIT", 0.05):
            for _ in range(4):
                self.assertEqual(self.recover(), (questions.SLOW, []))
            [flag] = self.flags()
            self.assertIn("coder restart skipped 3 times in a row: the mail relay is still running", flag.subject)
            release.set()
            drain_relays()
            self.assertEqual(self.recover(), ("ran", ["ctx_old_1"]))
        self.assertEqual((len(self.calls("reply")), self.flags()), (1, []))

    def test_a_failed_relay_still_holds_the_restart(self):
        with patch.object(self.orca, "reply", side_effect=OrcaError("reply failed")):
            for _ in range(3):
                self.assertEqual(self.recover(), (questions.UNKNOWN, []))
        [flag] = self.flags()
        self.assertIn("mail state could not be confirmed", flag.subject)

    def test_alternating_mail_failures_keep_one_restart_flag_with_the_latest_reason(self):
        inbox_error = OrcaError("inbox unavailable")
        with (patch.object(self.orca, "read_mail", side_effect=[inbox_error, [], inbox_error]),
              patch.object(self.orca, "reply", side_effect=OrcaError("reply failed"))):
            for count, reason in enumerate((questions.INBOX_UNKNOWN, questions.UNKNOWN, questions.INBOX_UNKNOWN), 1):
                self.assertEqual(self.recover(), (reason, []))
                drain_relays()
                leases = self.leases()
                self.assertEqual(leases[0].session, self.first.session)
                self.assertEqual(leases[0].updated_at, self.first.updated_at)
                roadmap = list(questions.restart_mail_flags(self.accounts.path, leases))
                if count == 1:
                    self.assertEqual((self.flags(), roadmap), ([], []))
                else:
                    [notice], [flag] = self.flags(), roadmap
                    cause = reason.removeprefix("skipped: ")
                    self.assertIn(cause, notice.subject)
                    self.assertEqual(flag["reason"], f"Restart blocked: {cause}")
