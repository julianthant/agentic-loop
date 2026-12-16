import json
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import ask
from fleet.loop.mail.registration import register
from fleet.loop.run.harness import restart_unless_live
from fleet.loop.run.questions import admit, answer_leases, mail_job, relay_late_answers
from fleet.orca import OrcaError
from fleet.store import Decision, DecisionsStore, StoreError, open_project
from fleet.store.accounts import AccountKey, UsageReading, UsageWindow
from fleet.store.questions import QuestionLeases
from tests.loop.run.support import LoopCase, drain_relays, row
from tests.loop.run.test_harness import shown


class QuestionTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.decisions = DecisionsStore(self.accounts.path)
        self.orca = self.orcas["mac"]

    def ask(self, sender="ctx_old_1", answer=None, question="msg_q"):
        self.decisions.add(Decision(question, "question", sender, "#1: Merge?", "#1: Merge?", self.clock.now,
                                    forward_id=f"{question}_fwd", answer=answer))

    def answers(self):
        with open_project(self.project.database) as store:
            return {row["id"]: row["answer"] for row in store._connection.execute("SELECT id, answer FROM questions")}

    def admit(self, lease, projects=None):
        ran = []
        result = admit(self.orca, self.accounts.path, self.logs.append, projects or [self.project], self.project, lease,
                       lambda current: ran.append(current.session.dispatch) or "ran", accounts=None)
        return result, ran

    def poll(self):
        return mail_job(self.orca, self.accounts.path, self.logs.append, [self.project])()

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

    def test_live_reply_keeps_its_decision_until_the_wait_can_be_cleared(self):
        self.open_lease(age=60)
        self.ask(answer="Yes, merge it.")
        with open_project(self.project.database) as store:
            store.open_question("msg_q", "ctx_old_1")
        with patch("fleet.store.questions.QuestionLeases.question_delivered", side_effect=StoreError("write failed")):
            self.check()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], ["msg_q"])
        self.assertEqual(self.answers(), {"msg_q": None})

        self.check()
        self.assertEqual(self.decisions.list_decisions(), [])
        self.assertEqual(self.answers(), {})
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))
        self.assertLess(lease.age_seconds, 60)
        first, retry = self.calls("reply")
        self.assertEqual(first["request"], retry["request"])

    def test_an_answer_for_an_ended_session_restarts_it_with_the_answer(self):
        self.open_lease(age=60)
        self.ask(answer="Yes, merge it.")
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.poll()
        self.assertEqual(self.answers(), {"msg_q": "Yes, merge it."})
        self.check()
        [start] = self.calls("start_worker")
        self.assertIn("Yes, merge it.", start["brief"])
        self.assertIn("fleet track", start["brief"])
        [lease] = self.leases()
        self.assertEqual((lease.restarts, lease.session.dispatch, self.answers()), (1, "ctx_1", {}))
        self.assertEqual(self.decisions.list_decisions(), [])
        self.assertIn(("stop_worker", {"dispatch": "ctx_old_1", "terminal": "term_old_1"}), self.orca.calls)

    def test_a_fenced_reply_is_saved_and_the_late_relay_retries_a_replaced_lease(self):
        self.open_lease(age=60)
        self.ask(answer="Proceed.")
        self.orca.fail_next("reply", code="consumer_fenced")
        self.poll()
        drain_relays()
        self.assertEqual(self.answers(), {"msg_q": "Proceed."})
        self.assertEqual(self.decisions.list_decisions(), [])
        [old] = self.leases()
        with open_project(self.project.database) as store:
            store.restart_session(old, replace(old.session, dispatch="ctx_first", terminal="term_first"))
        send = self.orca.send_mail

        def restart_during_send(**message):
            if message["to"] == "term_first":
                [first] = self.leases()
                with open_project(self.project.database) as store:
                    store.restart_session(first, replace(first.session, dispatch="ctx_second", terminal="term_second"))
                raise OrcaError("consumer fenced", code="consumer_fenced")
            return send(**message)

        with patch.object(self.orca, "send_mail", side_effect=restart_during_send) as attempts:
            relay_late_answers([self.project], self.orcas, self.logs.append, self.accounts.path)
            drain_relays()

        first, second = [attempt.kwargs for attempt in attempts.call_args_list]
        self.assertEqual((first["to"], second["to"]), ("term_first", "term_second"))
        self.assertIn("ctx_second", second["request"])
        self.assertNotEqual(first["request"], second["request"])
        self.assertEqual(first["body"], second["body"])
        self.assertEqual(self.answers(), {})

    def test_a_question_that_arrives_as_the_harness_dies_keeps_the_coder_waiting(self):
        self.open_lease(age=60)
        self.orca.harness["ctx_old_1"] = shown(self.clock, verdict="exited")
        self.check()
        self.orca.inbox = [{"id": "msg_q", "type": "question", "subject": "#1: Merge?", "body": "#1: Merge?",
                            "from_handle": "dispatch:ctx_old_1", "thread_id": "msg_q",
                            "payload": json.dumps({"dispatchId": "ctx_old_1"})}]
        self.check()
        self.assertEqual(self.calls("start_worker"), [])
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))

    def test_an_account_switch_waits_while_the_coder_has_a_listed_question(self):
        full = (UsageWindow("session", 100, time.time() + 3600),)
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(time.time(), full),
                                   AccountKey("mac", "codex", "acct-mac-2"): UsageReading(time.time(), ())},
                                  now=time.time())
        self.open_lease(age=60)
        self.ask()
        self.check()
        self.assertEqual(self.calls("start_worker"), [])
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac", 0))

    def test_an_answer_reaches_its_lease_past_a_broken_project(self):
        self.open_lease(age=60)
        broken = SimpleNamespace(repository="example-org/broken", database=self.dir)
        logs = []
        self.assertTrue(answer_leases([broken, self.project], logs.append, "msg_q", "ctx_old_1", "Yes, merge it."))
        self.assertEqual(self.answers(), {"msg_q": "Yes, merge it."})
        self.assertFalse(answer_leases([broken], logs.append, "msg_r", "ctx_old_1", "Yes, merge it."))
        self.assertTrue(logs)

    def test_an_answer_with_no_owning_lease_stays_listed_until_the_owner_appears(self):
        self.ask(answer="Yes, merge it.")
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.check()
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], ["msg_q"])
        self.open_lease(age=60)
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.poll()
        self.assertEqual((self.answers(), self.decisions.list_decisions()), ({"msg_q": "Yes, merge it."}, []))

    def test_two_answers_for_an_ended_session_go_into_one_restart_in_order(self):
        self.open_lease(age=60)
        self.ask(answer="First answer.", question="msg_q1")
        self.ask(answer="Second answer.", question="msg_q2")
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.orca.fail_next("reply", code="dispatch_inactive")
        self.poll()
        drain_relays()
        self.assertEqual(self.calls("start_worker"), [])
        self.assertEqual(self.answers(), {"msg_q1": "First answer.", "msg_q2": "Second answer."})
        self.check()
        [start] = self.calls("start_worker")
        self.assertLess(start["brief"].index("First answer."), start["brief"].index("Second answer."))
        self.assertEqual(self.answers(), {})
        self.assertEqual(self.decisions.list_decisions(), [])

    def test_an_answer_that_misses_the_frozen_brief_reaches_the_successor(self):
        self.open_lease(age=60)
        [old] = self.leases()
        with open_project(self.project.database) as store:
            store.hold_answer("msg_q1", "ctx_old_1", "In the brief.")
            store.freeze_brief(old, "launch")
            store.hold_answer("msg_q2", "ctx_old_1", "After the brief.")
            store.bind_launch("launch", "ctx_new")
            store.restart_session(old, replace(old.session, dispatch="ctx_new", terminal="term_new"))
        self.check()
        [sent] = [call for call in self.calls("send_mail") if "After the brief." in call["body"]]
        self.assertEqual(sent["to"], "term_new")
        self.assertNotIn("In the brief.", sent["body"])
        self.assertEqual(self.answers(), {})

    def test_a_queued_wake_does_nothing_once_a_question_is_registered(self):
        self.open_lease(age=3 * 60 * 60)
        [queued] = self.leases()
        with open_project(self.project.database) as store:
            store.open_question("ask:local", "ctx_old_1")
        self.assertEqual(self.admit(queued), (None, []))
        with open_project(self.project.database) as store:
            store.drop_question("ask:local")
        self.ask()
        self.assertEqual(self.admit(queued), (None, []))
        self.decisions.resolve("msg_q")
        self.assertEqual(self.admit(queued), ("ran", ["ctx_old_1"]))

    def test_a_local_ask_waits_for_an_already_admitted_wake_to_finish(self):
        self.open_lease(age=3 * 60 * 60)
        [queued] = self.leases()
        admitted, asking, sent, finish_wake = Event(), Event(), Event(), Event()

        def wake(_):
            admitted.set()
            if not finish_wake.wait(5):
                raise AssertionError("wake did not finish")

        def send():
            asking.set()
            return ask.run(Namespace(sender=queued.session.terminal, issue=queued.issue, question=["Merge?"]))

        def ask_orca(*_):
            sent.set()
            return {"messageId": "msg_q"}

        env = {"FLEET_DB": str(self.project.database), "FLEET_DISPATCH_ID": queued.session.dispatch,
               "FLEET_ROLE": queued.role, "ORCA_TERMINAL_HANDLE": queued.session.terminal}
        with (patch.dict("os.environ", env), patch("pathlib.Path.home", return_value=self.dir),
              patch("fleet.cli.ask.Orca", return_value=SimpleNamespace(ask=ask_orca)),
              ThreadPoolExecutor(2) as executor):
            effect = executor.submit(self.loop._admit, self.project, queued, wake)
            try:
                self.assertTrue(admitted.wait(5))
                question = executor.submit(send)
                self.assertTrue(asking.wait(5))
                self.assertFalse(sent.wait(0.25))
            finally:
                finish_wake.set()
            effect.result(timeout=5)
            self.assertEqual(question.result(timeout=5), 0)
        self.assertTrue(sent.is_set())

    def test_an_answer_for_one_question_does_not_admit_a_wake_during_another(self):
        self.open_lease(age=3 * 60 * 60)
        [queued] = self.leases()
        with open_project(self.project.database) as store:
            store.open_question("msg_open", queued.session.dispatch)
            store.hold_answer("msg_answered", queued.session.dispatch, "Yes, merge it.")
        self.assertEqual(self.admit(queued), (None, []))

    def test_unknown_mail_state_defers_a_queued_wake(self):
        self.open_lease(age=3 * 60 * 60)
        [queued] = self.leases()
        self.orca.fail_next("read_mail")
        self.assertEqual(self.admit(queued), (None, []))
        self.assertEqual(self.admit(queued), ("ran", ["ctx_old_1"]))
        self.assertEqual(self.calls("send_text"), [])

    def hold_failed_registration(self, kind):
        self.open_lease(age=60)
        self.open_lease(age=60, issue=2)
        first, second = self.leases()
        self.orca.inbox = [{"id": "msg_x", "type": kind, "subject": "#1: Merge?", "body": "#1: Merge?",
                            "from_handle": first.session.terminal}]
        original = QuestionLeases.open_question

        def failing(store, question, *args, **kwargs):
            if question == "msg_x":
                raise StoreError("write failed")
            return original(store, question, *args, **kwargs)

        with patch.object(QuestionLeases, "open_question", failing):
            self.assertEqual(self.admit(second), ("ran", ["ctx_old_2"]))
            self.assertEqual(self.admit(first), (None, []))

    def test_a_failed_question_registration_holds_only_its_sender(self):
        self.hold_failed_registration("question")

    def test_a_failed_escalation_registration_holds_only_its_sender(self):
        self.hold_failed_registration("escalation")

    def test_an_escalation_from_a_leased_coder_opens_its_wait_and_its_answer_settles_it(self):
        self.orca.titles["term_orchestrator"] = "Operator session"
        register(self.accounts, "term_orchestrator")
        self.open_lease(age=60)
        [lease] = self.leases()
        self.orca.inbox = [{"id": "msg_e", "type": "escalation", "subject": "#1: Merge?", "body": "Merge?",
                            "from_handle": lease.session.terminal}]
        self.poll()
        self.assertEqual(self.answers(), {"msg_e": None})
        [forwarded] = self.decisions.list_decisions()
        self.assertEqual((forwarded.message_id, forwarded.kind), ("msg_e", "question"))
        self.assertEqual([mail["to"] for mail in self.calls("send_mail")], ["term_orchestrator"])
        self.poll()
        self.assertEqual(len(self.calls("send_mail")), 1)
        self.orca.inbox = [{"id": "msg_a", "type": "status", "thread_id": forwarded.forward_id,
                            "body": "Yes, merge it.", "from_handle": "term_orchestrator"}]
        self.poll()
        self.poll()
        [reply] = self.calls("reply")
        self.assertEqual(reply["message_id"], "msg_e")
        self.assertTrue(reply["body"].endswith("Yes, merge it."))
        self.assertEqual((self.answers(), self.decisions.list_decisions()), ({}, []))

    def test_an_admitted_action_does_not_block_unrelated_mail_or_work(self):
        self.open_lease(age=60)
        self.open_lease(age=60, issue=2)
        first, second = self.leases()
        admitted, finish = Event(), Event()

        def slow(_):
            admitted.set()
            if not finish.wait(15):
                raise AssertionError("the first worker's action did not finish")

        poll = mail_job(self.orca, self.accounts.path, self.logs.append, [self.project])
        with ThreadPoolExecutor(2) as executor:
            action = executor.submit(self.loop._admit, self.project, first, slow)
            try:
                self.assertTrue(admitted.wait(5))
                self.orca.titles["term_orchestrator"] = "Operator session"
                register(self.accounts, "term_orchestrator")
                self.orca.inbox = [{"id": "msg_first", "type": "question", "subject": "#1: Merge?",
                                    "body": "Merge?", "from_handle": first.session.terminal}]
                self.ask(sender=second.session.dispatch, answer="Continue.", question="msg_second")
                executor.submit(poll).result(timeout=5)
                self.assertEqual([reply["message_id"] for reply in self.calls("reply")], ["msg_second"])
                _, current_second = self.leases()
                self.assertEqual(executor.submit(self.admit, current_second).result(timeout=5), ("ran", ["ctx_old_2"]))
                self.assertEqual(self.calls("send_mail"), [])
            finally:
                finish.set()
            action.result(timeout=5)

        poll()
        self.assertEqual([mail["to"] for mail in self.calls("send_mail")], ["term_orchestrator"])
        with open_project(self.project.database) as store:
            self.assertEqual(store.waiting_dispatches(), {first.session.dispatch})

    def test_a_persistent_reply_failure_does_not_block_another_workers_prompt(self):
        self.open_lease(age=60)
        self.open_lease(age=60, issue=2)
        first, second = self.leases()
        self.ask(sender=f"dispatch:{first.session.dispatch}", answer="Yes, merge it.")
        with patch.object(self.orca, "reply", side_effect=OrcaError("temporary failure")) as reply:
            self.assertEqual(self.admit(first), (None, []))
            self.loop._admit(self.project, second, lambda current: self.orca.send_text(
                current.session.terminal, "Renew your lease."))
        self.assertEqual(reply.call_count, 1)
        self.assertEqual([decision.message_id for decision in self.decisions.list_decisions()], ["msg_q"])
        self.assertEqual([prompt["terminal"] for prompt in self.calls("send_text")], [second.session.terminal])

    def test_a_live_reply_inside_a_queued_dead_harness_restart_keeps_the_session(self):
        self.open_lease(age=3 * 60 * 60)
        [queued] = self.leases()
        self.ask(answer="Yes, merge it.")
        restarted = []
        result = restart_unless_live(self.orca, self.project, queued, self.accounts, self.clock,
                                     lambda: restarted.append(True), None, self.loop._admit)
        self.assertEqual((result, restarted), (None, []))
        [reply] = self.calls("reply")
        self.assertTrue(reply["body"].endswith("Yes, merge it."))
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.restarts), ("ctx_old_1", 0))

    def test_a_waiting_coder_leaves_the_switch_seat_to_another_coder(self):
        full = (UsageWindow("session", 100, time.time() + 3600),)
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(time.time(), full),
                                   AccountKey("mac", "codex", "acct-mac-2"): UsageReading(time.time(), ())},
                                  now=time.time())
        self.tracking.rows = [row(status="In Progress"),
                              row(2, status="In Progress", body="Tier: normal\nKind: backend\nBranch: `task/b`")]
        self.open_lease(age=60)
        self.open_lease(age=60, issue=2)
        self.ask()
        records = self.check()["actions"]
        self.assertEqual({record["issue"] for record in records if record["kind"] == "switch"}, {2})
        [start] = self.calls("start_worker")
        self.assertIn("#2", start["title"])
        self.assertEqual({lease.issue: lease.session.account for lease in self.leases()},
                         {1: "acct-mac", 2: "acct-mac-2"})
