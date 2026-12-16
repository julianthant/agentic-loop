import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.mail import check_mail, sort_mail
from fleet.loop.mail.registration import register
from fleet.orca import OrcaError
from fleet.orca.fake import FakeOrca
from fleet.store import Decision, DecisionsStore
from fleet.store.accounts import AccountsStore, AccountsStoreError


def message(id, type, *, outcome=None, thread=None, body="text"):
    payload = {"dispatchId": "ctx_worker", "taskId": "task_1"}
    if outcome:
        payload["outcome"] = outcome
    return {"id": id, "type": type, "subject": "Subject", "body": body, "from_handle": "dispatch:ctx_worker",
            "thread_id": thread or id, "payload": json.dumps(payload)}


class MailTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = DecisionsStore(Path(directory.name) / "accounts.sqlite3")
        self.orca = FakeOrca()
        self.orca.titles["term_orchestrator"] = "orchestrator"
        register(AccountsStore(self.store.path), "term_orchestrator")
        self.logs = []
        self.answers = []

    def check(self, *batch, taken=True, asked=None):
        self.orca.inbox = list(batch)
        return check_mail(self.orca, self.store, self.logs.append, now=lambda: 100, asked=asked,
                          answered=lambda question, sender, answer: self.answers.append((question, sender, answer))
                          or taken)

    def calls(self, method):
        return [fields for name, fields in self.orca.calls if name == method]

    def test_mail_follows_the_registered_terminal_after_its_tab_is_renamed(self):
        self.orca.titles["term_orchestrator"] = "Coding the latest turn"
        self.orca.titles["term_other"] = "orchestrator"

        self.check(message("q1", "question"))

        self.assertEqual([send["to"] for send in self.calls("send_mail")], ["term_orchestrator"])
        self.assertEqual(self.calls("find_tab"), [])

    def test_each_mail_type_lands_in_its_pile(self):
        cases = [
            (message("m1", "question"), "forward"),
            (message("m2", "worker_done", outcome="failed"), "forward"),
            (message("m3", "worker_done", outcome="succeeded"), "drop"),
            (message("m4", "status"), "drop"),
            (message("m5", "escalation"), "forward"),
            (message("m9", "decision_gate"), "drop"),
            (message("m6", "handoff"), "drop"),
            (message("m7", "status", thread="fwd1"), "answer"),
            (message("m8", "question", thread="fwd1"), "answer"),
        ]
        for mail, pile in cases:
            with self.subTest(mail=mail["id"]):
                self.assertEqual(sort_mail(mail, {"fwd1"}), pile)

    def test_question_and_failed_report_are_forwarded_and_listed_others_logged(self):
        self.check(message("m1", "question"), message("m2", "worker_done", outcome="failed"),
                   message("m3", "worker_done", outcome="succeeded"), message("m4", "status"))
        listed = {decision.message_id: decision for decision in self.store.list_decisions()}
        self.assertEqual(set(listed), {"m1", "m2"})
        self.assertEqual(listed["m2"].kind, "failed report")
        self.assertEqual(listed["m1"].sender, "ctx_worker")
        sends = self.calls("send_mail")
        self.assertEqual([(send["to"], send["kind"]) for send in sends],
                         [("term_orchestrator", "question"), ("term_orchestrator", "question")])
        self.assertEqual(len(self.logs), 2)
        self.assertTrue(all("dropped" in line for line in self.logs))

    def test_an_escalation_is_forwarded_as_a_question_and_its_answer_reaches_the_asker(self):
        self.check(message("e1", "escalation"))
        [decision] = self.store.list_decisions()
        self.assertEqual((decision.message_id, decision.kind, decision.sender), ("e1", "question", "ctx_worker"))
        self.assertEqual([(send["to"], send["kind"]) for send in self.calls("send_mail")],
                         [("term_orchestrator", "question")])
        self.check(message("a1", "status", thread=decision.forward_id, body="Go ahead"))
        self.check()
        [reply] = self.calls("reply")
        self.assertEqual(reply["message_id"], "e1")
        self.assertTrue(reply["body"].endswith("\n\nGo ahead"))
        self.assertEqual(self.answers, [("e1", "ctx_worker", None)])
        self.assertEqual(self.store.list_decisions(), [])

    def test_a_repeated_escalation_is_forwarded_once(self):
        self.check(message("e1", "escalation"))
        self.check(message("e1", "escalation"))
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.assertEqual(len(self.calls("send_mail")), 1)

    def test_a_forwarded_item_is_listed_and_sent_once(self):
        self.check(message("m1", "question"))
        self.check(message("m1", "question"))
        self.check()
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.assertEqual(len(self.calls("send_mail")), 1)

    def test_a_forward_with_a_lost_record_is_recovered_from_its_receipt(self):
        mark = self.store.mark_forwarded

        def fail(*_):
            raise AccountsStoreError("database is locked")

        self.store.mark_forwarded = fail
        self.check(message("m1", "question"))
        self.store.mark_forwarded = mark
        register(AccountsStore(self.store.path), "term_successor")
        self.check()

        [first] = self.calls("send_mail")
        [listed] = self.store.list_decisions()
        self.assertEqual(listed.forward_id, self.orca.sent[first["request"]])

    def test_an_undelivered_forward_follows_the_successor_registration(self):
        self.orca.fail_next("send_mail")
        self.check(message("m1", "question"))
        register(AccountsStore(self.store.path), "term_successor")
        self.check()

        first, retry = self.calls("send_mail")
        self.assertNotEqual(first["to"], "term_successor")
        self.assertEqual(retry["to"], "term_successor")
        [listed] = self.store.list_decisions()
        self.assertEqual(listed.forward_id, self.orca.sent[retry["request"]])

    def test_an_unsettled_forward_waits_before_following_the_successor(self):
        self.orca.fail_next("send_mail")
        self.check(message("m1", "question"))
        register(AccountsStore(self.store.path), "term_successor")
        with patch.object(self.orca, "mail_receipt", return_value={"state": "pending"}):
            self.check()

        self.assertEqual(len(self.calls("send_mail")), 1)
        [listed] = self.store.list_decisions()
        self.assertIsNone(listed.forward_id)

    def test_answer_is_relayed_to_the_sender_once_and_the_item_leaves_the_list(self):
        self.check(message("m1", "question"))
        forward_id = self.store.list_decisions()[0].forward_id
        self.check(message("a1", "status", thread=forward_id, body="Yes"),
                   message("a2", "status", thread=forward_id, body="Second answer"))
        self.check()
        [reply] = self.calls("reply")
        self.assertEqual(reply["message_id"], "m1")
        self.assertTrue(reply["body"].endswith("\n\nYes"))
        self.assertIn("replaces any decision you made yourself", reply["body"])
        self.assertIn("fleet track", reply["body"])
        self.assertEqual(self.store.list_decisions(), [])
        self.assertEqual(self.answers, [("m1", "ctx_worker", None)])

    def test_an_answer_is_kept_for_the_session_until_its_lease_takes_it(self):
        self.check(message("m1", "question"), message("m2", "worker_done", outcome="failed"))
        forwards = {decision.message_id: decision.forward_id for decision in self.store.list_decisions()}
        failing = [RuntimeError("database is locked")]

        def answered(question, sender, answer):
            if failing:
                raise failing.pop()
            self.answers.append((question, sender, answer))
            return True

        self.orca.inbox = [message("a1", "status", thread=forwards["m1"], body="Yes"),
                           message("a2", "status", thread=forwards["m2"], body="Restart it")]
        self.assertEqual(check_mail(self.orca, self.store, self.logs.append, now=lambda: 100, answered=answered),
                         {"ctx_worker"})
        self.assertEqual([decision.message_id for decision in self.store.list_decisions()], ["m1"])
        self.check()
        self.assertEqual(self.answers, [("m1", "ctx_worker", None)])
        self.assertEqual(self.store.list_decisions(), [])

    def test_a_previously_stored_answer_to_a_stuck_decision_is_never_relayed(self):
        repository = "team/project"
        decision = Decision("team/project#7:hard:fix:1", "stuck", repository, "#7 stuck: 3 FIX rounds",
                            "", 1, forward_id="notification", answer="Investigating")
        self.store.sync_backstop(repository, [decision])
        for _ in range(2):
            self.orca.fail_next("reply", code="runtime_error")
            self.check()
        self.assertEqual(self.calls("reply"), [])
        self.assertEqual(self.logs, [])
        self.assertEqual(self.store.list_decisions(), [decision])

    def test_a_notice_is_logged_only_by_the_relay_that_consumes_its_receipt(self):
        self.store.add(Decision("stuck", "stuck", "team/project", "#7 stuck", "", 1, forward_id="notification"))
        self.orca.inbox = [message("notice", "status", thread="notification")]

        def overlap(works):
            check_mail(self.orca, self.store, self.logs.append)
            return {asker for asker, work in works.items() if not work()}

        check_mail(self.orca, self.store, self.logs.append, relay=overlap)
        self.assertEqual(self.logs, ["fleet loop: mail notice: ignored reply to a loop notification"])

    def test_restart_after_a_failed_relay_neither_drops_nor_repeats_it(self):
        self.check(message("m1", "question"))
        forward_id = self.store.list_decisions()[0].forward_id
        self.orca.fail_next("reply")
        self.check(message("a1", "status", thread=forward_id, body="Yes"))
        self.assertEqual(self.store.list_decisions()[0].answer, "Yes")
        restarted = FakeOrca()
        restarted.sent = self.orca.sent
        self.orca = restarted
        self.check()
        self.check()
        self.assertEqual(len(self.calls("reply")), 1)
        self.assertEqual(self.store.list_decisions(), [])

    def test_restart_after_a_relay_whose_record_was_lost_replays_the_same_reply(self):
        self.check(message("m1", "question"))
        forward_id = self.store.list_decisions()[0].forward_id
        resolve = self.store.resolve
        self.store.resolve = lambda message_id: (_ for _ in ()).throw(RuntimeError("crash"))
        self.check(message("a1", "status", thread=forward_id, body="Yes"))
        self.store.resolve = resolve
        self.check()
        requests = [reply["request"] for reply in self.calls("reply")]
        self.assertEqual(len(set(requests)), 1)
        self.assertEqual(self.store.list_decisions(), [])

    def test_a_crash_before_the_batch_is_stored_replays_it_on_the_next_check(self):
        class Crash(BaseException):
            pass

        receive = self.store.receive
        self.store.receive = lambda *args, **fields: (_ for _ in ()).throw(Crash())
        with self.assertRaises(Crash):
            self.check(message("m1", "question"))
        self.store.receive = receive
        restarted = FakeOrca()
        restarted.titles, restarted.reads = self.orca.titles, self.orca.reads
        self.orca = restarted
        self.check()
        self.assertEqual([decision.message_id for decision in self.store.list_decisions()], ["m1"])
        self.check(message("m2", "question"))
        self.assertEqual(len(self.store.list_decisions()), 2)
        reads = [call["request"] for call in self.calls("read_mail")]
        self.assertEqual(len(reads), 2)
        self.assertNotEqual(*reads)

    def test_a_failed_store_write_keeps_the_read_open_for_a_replay(self):
        receive = self.store.receive
        self.store.receive = lambda *args, **fields: (_ for _ in ()).throw(AccountsStoreError("database is locked"))
        self.check(message("m1", "question"), message("m2", "question"))
        self.assertEqual(self.store.list_decisions(), [])
        self.store.receive = receive
        self.check()
        self.assertEqual([decision.message_id for decision in self.store.list_decisions()], ["m1", "m2"])

    def test_mail_resumes_after_a_coordinator_change_fences_the_read_replay(self):
        request = self.store.read_request("previous-coordinator")
        self.orca.reads[request] = [message("m1", "question")]
        self.orca.fail_next("read_mail", code="request_mismatch")

        self.check(message("m2", "question"))

        self.assertEqual([row.message_id for row in self.store.list_decisions()], ["m1", "m2"])
        self.assertEqual([call["request"] for call in self.calls("mail_receipt")], [request])
        self.assertEqual(len(self.calls("send_mail")), 2)

    def test_a_mismatched_read_without_a_receipt_keeps_its_reservation(self):
        request = self.store.read_request("previous-coordinator")
        self.orca.fail_next("read_mail", code="request_mismatch")

        self.assertIsNone(self.check())
        self.assertEqual(self.store.read_request("another-request"), request)

    def test_a_replayed_receipt_fails_closed_when_the_current_inbox_cannot_be_read(self):
        stale = self.store.read_request("previous-coordinator")
        self.orca.reads[stale] = []

        def read(*, request):
            raise OrcaError("down", code="request_mismatch" if request == stale else "timeout")

        with patch.object(self.orca, "read_mail", side_effect=read):
            self.assertIsNone(self.check())

    def test_a_failed_store_write_skips_the_relay_pass(self):
        self.check(message("m1", "question"))
        forward_id = self.store.list_decisions()[0].forward_id
        receive = self.store.receive
        self.store.receive = lambda *args, **fields: (_ for _ in ()).throw(AccountsStoreError("database is locked"))
        self.check(message("a1", "status", thread=forward_id, body="Yes"), message("m2", "question"))
        self.assertEqual(self.calls("reply"), [])
        self.assertEqual(len(self.store.list_decisions()), 1)
        self.store.receive = receive

    def test_an_answer_for_a_finished_sender_leaves_the_list(self):
        self.check(message("m1", "question"))
        forward_id = self.store.list_decisions()[0].forward_id
        self.orca.reply = lambda *args, **kwargs: (_ for _ in ()).throw(OrcaError("closed", "dispatch_inactive"))
        self.check(message("a1", "status", thread=forward_id, body="Yes"))
        self.assertEqual(self.store.list_decisions(), [])
        self.assertIn("finished", self.logs[-1])
        self.assertEqual(self.answers, [("m1", "ctx_worker", "Yes")])

    def test_an_undelivered_answer_no_lease_took_stays_listed_until_one_does(self):
        self.check(message("m1", "question"))
        forward_id = self.store.list_decisions()[0].forward_id
        self.orca.reply = lambda *args, **kwargs: (_ for _ in ()).throw(OrcaError("closed", "dispatch_inactive"))
        self.check(message("a1", "status", thread=forward_id, body="Yes"), taken=False)
        self.assertEqual([decision.answer for decision in self.store.list_decisions()], ["Yes"])
        self.check()
        self.assertEqual(self.store.list_decisions(), [])
        self.assertEqual(self.answers, [("m1", "ctx_worker", "Yes")] * 2)

    def test_a_stale_send_retries_the_same_request_and_keeps_the_question_visible(self):
        self.orca.fail_next("send_mail", code="terminal_handle_stale")
        self.orca.fail_next("send_mail", code="terminal_handle_stale")
        self.check(message("m1", "question"))
        self.check()
        [decision] = self.store.list_decisions()
        self.assertEqual(decision.message_id, "m1")
        self.assertIsNone(decision.forward_id)
        first, retry = self.calls("send_mail")
        self.assertEqual(first["to"], "term_orchestrator")
        self.assertEqual(retry["request"], first["request"])
        self.assertTrue(any("mail m1:" in line and "send_mail failed" in line for line in self.logs))
        register(AccountsStore(self.store.path), "term_new")
        self.check()
        self.assertEqual([send["to"] for send in self.calls("send_mail")],
                         ["term_orchestrator", "term_orchestrator", "term_new"])
        self.assertIsNotNone(self.store.list_decisions()[0].forward_id)

    def test_a_malformed_message_does_not_lose_the_rest_of_its_batch(self):
        self.check({"type": "question"}, message("m2", "question"))
        self.assertEqual([decision.message_id for decision in self.store.list_decisions()], ["m2"])

    def test_one_failing_item_does_not_hold_up_the_next(self):
        self.orca.fail_next("send_mail")
        self.check(message("m1", "question"), message("m2", "question"))
        forwarded = [decision.message_id for decision in self.store.list_decisions() if decision.forward_id]
        self.assertEqual(forwarded, ["m2"])
        self.check()
        self.assertTrue(all(decision.forward_id for decision in self.store.list_decisions()))

    def test_a_question_is_registered_by_its_id_and_the_poll_reports_failures(self):
        asked = []
        self.assertEqual(self.check(message("m1", "question"), asked=lambda question, sender: asked.append(
            (question, sender)) or True), set())
        self.assertEqual(asked, [("m1", "ctx_worker")])
        self.assertEqual(self.check(message("m2", "question"), asked=lambda question, sender: False), {"ctx_worker"})
        self.orca.fail_next("read_mail")
        self.assertIsNone(self.check())
        self.assertEqual(self.check(), set())
