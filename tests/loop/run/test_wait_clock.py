from unittest.mock import patch

from fleet.loop.decide.wait_clock import settle_reason, wake_text
from fleet.loop.run import wait_clock
from fleet.store import Decision, DecisionsStore, custody
from fleet.store.accounts import AccountsStoreError

from .ruling_case import RulingCase
from .support import MACHINE, REPO, row

MINUTE = 60
OPERATOR = "Waiting on: operator to choose a window"
SETTLED = f"fleet loop: mail msg_q: settled: {settle_reason(30)}"


class WaitClockTest(RulingCase):
    def setUp(self):
        super().setUp()
        self.decisions = DecisionsStore(self.accounts.path)
        self.orca = self.orcas["mac"]

    def question(self, name="msg_q", body="#1: A or B?", forwarded=True):
        self.ask(name, reply=False)
        self.decisions.add(Decision(name, "question", "ctx_old_1", body, body, self.clock.now,
                                    forward_id=f"{name}_fwd" if forwarded else None))

    def journal(self, *messages):
        self.enterContext(patch.object(self.decisions, "journaled", return_value=list(messages)))
        self.enterContext(patch.object(wait_clock, "DecisionsStore", return_value=self.decisions))

    def listed(self):
        return [decision.message_id for decision in self.decisions.list_decisions() if decision.kind == "question"]

    def mails(self):
        return [fields for verb, fields in self.orca.calls if verb == "send_mail"]

    def later(self, minutes):
        self.clock.now += minutes * MINUTE
        kinds = set()
        for _ in range(4):
            kinds |= {action["kind"] for action in self.check()["actions"] if action["issue"] == 1}
        return kinds & {"prompt", "restart"}

    def request(self, key, dispatch="ctx_old_1", terminal="term_old_1"):
        return f"fleet:wait-clock:{REPO}:1:mac:{terminal}:{dispatch}:{key}"

    def test_an_unanswered_question_wakes_the_coder_once_and_leaves_the_list(self):
        self.question()
        self.event("stop")
        self.assertEqual((self.later(25), self.mails()), (set(), []))
        self.assertEqual(self.later(6), set())
        [mail] = self.mails()
        self.assertEqual((mail["to"], mail["kind"], mail["body"]), ("term_old_1", "handoff", wake_text(30)))
        self.assertEqual(mail["request"], self.request("question:msg_q"))
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.logs.count(SETTLED), 1)
        with self.store() as store:
            self.assertEqual(store.waiting_dispatches(), frozenset())
            self.assertTrue(store.open_question("msg_q", "ctx_old_1"))
            self.assertEqual(store.waiting_dispatches(), frozenset())
        self.assertEqual(self.later(16), {"restart"})
        self.assertEqual(len(self.mails()), 1)

    def test_a_wake_whose_settlement_was_lost_repeats_under_the_same_request(self):
        self.question()
        self.event("stop")
        with patch.object(wait_clock, "settle", side_effect=AccountsStoreError("write failed")):
            self.later(31)
        self.assertEqual(self.listed(), ["msg_q"])
        self.restart_loop()
        self.later(1)
        self.assertEqual({mail["request"] for mail in self.mails()}, {self.request("question:msg_q")})
        self.assertEqual(list(self.orca.woken), [self.request("question:msg_q")])
        self.assertEqual((self.listed(), self.logs.count(SETTLED)), ([], 1))

    def test_a_paused_loop_and_a_zero_setting_send_nothing(self):
        self.question()
        self.event("stop")
        self.loop.paused = True
        self.later(31)
        self.loop.paused, self.loop.machine = False, MACHINE | {"wait_minutes": 0}
        self.later(31)
        self.assertEqual((self.mails(), self.listed()), ([], ["msg_q"]))
        self.loop.machine = MACHINE | {"wait_minutes": 90}
        self.later(1)
        self.assertEqual(self.mails(), [])
        self.later(30)
        self.assertEqual([mail["body"] for mail in self.mails()], [wake_text(90)])

    def test_an_operator_wait_wakes_once_and_returns_the_coder_to_liveness(self):
        self.park_idle(OPERATOR)
        self.assertEqual((self.later(25), self.mails()), (set(), []))
        self.assertEqual(self.later(6), set())
        [lease] = self.leases()
        self.assertEqual([mail["request"] for mail in self.mails()], [self.request(f"step:{lease.park_id}")])
        self.assertEqual(lease.harness["wait_clock"], {"park": lease.park_id, "reason": OPERATOR})
        self.assertEqual(self.later(16), {"restart"})
        self.assertEqual(len(self.mails()), 1)

    def test_a_new_wait_and_a_replacement_each_get_their_own_wake(self):
        self.park_idle(OPERATOR)
        self.later(31)
        self.event("prompt")
        self.park_idle(OPERATOR)
        self.assertEqual((self.later(25), len(self.mails())), (set(), 1))
        self.later(6)
        seat = self.replace_worker()
        self.event("stop", **seat)
        self.later(1)
        [lease] = self.leases()
        self.assertEqual([mail["request"] for mail in self.mails()][2:],
                         [self.request(f"step:{lease.park_id}", **seat)])
        self.assertEqual(len(self.mails()), 3)

    def test_an_overdue_question_ends_the_operator_wait_recorded_for_it(self):
        self.question()
        self.park_idle("Waiting on: operator for msg_q")
        self.later(31)
        self.assertEqual([mail["request"] for mail in self.mails()], [self.request("question:msg_q")])
        self.assertEqual(self.later(16), {"restart"})
        self.assertEqual(len(self.mails()), 1)

    def test_waits_that_need_a_person_are_left_alone(self):
        self.question(body="#1: operator production release: ship 1.2 now?")
        self.event("stop")
        self.assertEqual((self.later(120), self.mails()), (set(), []))
        self.assertEqual(self.listed(), ["msg_q"])

    def test_a_person_only_step_is_left_alone(self):
        self.park_idle("Waiting on: operator sign-in for the staging VPN")
        self.assertEqual((self.later(120), self.mails()), (set(), []))

    def test_an_operator_preview_wait_is_left_alone(self):
        self.park_idle("Waiting on: operator preview of the new dashboard")
        self.assertEqual((self.later(120), self.mails()), (set(), []))

    def test_a_question_keeps_waiting_behind_ci_and_custody_waits(self):
        self.tracking.rows.append(row(2, status="In Progress"))
        self.open_lease(age=60, issue=2)
        self.question()
        self.park_idle("Waiting on: ci")
        self.assertEqual((self.later(120), self.mails()), (set(), []))
        with self.store() as store:
            for number in (2, 1):
                custody.take(store, "window", number, dispatch=f"ctx_old_{number}", terminal=f"term_old_{number}")
        self.event("prompt")
        self.park_idle("Coding")
        self.assertEqual((self.later(120), self.mails()), (set(), []))
        self.assertEqual(self.listed(), ["msg_q"])

    def test_a_forwarded_question_whose_reply_is_journaled_is_skipped(self):
        self.question()
        self.event("stop")
        self.journal({"id": "msg_done", "type": "worker_done"}, {"id": "msg_reply", "thread_id": "msg_q_fwd"})
        self.later(31)
        self.assertEqual((self.mails(), self.listed()), ([], ["msg_q"]))

    def test_an_unforwarded_question_wakes_past_journaled_mail_without_a_thread(self):
        self.question(forwarded=False)
        self.event("stop")
        self.journal({"id": "msg_done", "type": "worker_done"}, {"id": "msg_note", "type": "status", "thread_id": None})
        self.later(31)
        self.assertEqual([mail["request"] for mail in self.mails()], [self.request("question:msg_q")])
        self.assertEqual((self.listed(), self.logs.count(SETTLED)), ([], 1))

    def test_a_forward_that_only_threads_itself_is_not_a_reply(self):
        self.question()
        self.event("stop")
        self.journal({"id": "msg_q_fwd", "type": "question", "thread_id": "msg_q_fwd"})
        self.later(31)
        self.assertEqual([mail["request"] for mail in self.mails()], [self.request("question:msg_q")])
