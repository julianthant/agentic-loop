from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from unittest.mock import patch

from fleet.loop.run import Loop, backstop, tells
from fleet.store import Decision, DecisionsStore, open_project
from fleet.tracking.api.attention import operator_decisions, question_sample, wait_reasons

from .parked import ParkedCase
from .support import MACHINE, quiet_pull, row

WAKE = ("send_text", "term_old_1")
SEAT = {"dispatch": "ctx_old_1", "terminal": "term_old_1"}


class EarlyRulingsTest(ParkedCase):
    def setUp(self):
        super().setUp()
        stores = self.enterContext(ExitStack())
        for module in (backstop, tells):
            stores.enter_context(patch.object(module, "open_project", partial(open_project, clock=self.clock)))
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.event("prompt")

    def store(self):
        return open_project(self.project.database, clock=self.clock)

    def event(self, kind, **seat):
        self.clock.now += 2
        with self.store() as store:
            store.update_lease(1, "coder", **(seat or SEAT), event={"kind": kind})

    def ask(self, question, *, reply=True):
        self.clock.now += 2
        with self.store() as store:
            self.assertTrue(store.open_owned_question(f"ask:{question}", 1, "coder", **SEAT))
            self.assertTrue(store.finish_owned_question(f"ask:{question}", 1, "coder", *SEAT.values(), question))
        if reply:
            self.reply(question)

    def reply(self, question, after=2):
        self.clock.now += after
        with self.store() as store:
            self.assertEqual(store.question_delivered(question, SEAT["dispatch"]), 1)

    def rule(self, body="Ruling: proceed with msg_1.", author="OWNER", after=2):
        self.clock.now += after
        self.ruling(author, self.clock.now, number=1)
        self.tracking.rows[0]["comments"][-1]["body"] = body

    def park(self, text="Waiting on: operator", **seat):
        self.clock.now += 53
        self.tracking.rows[0]["card"]["step"] = {"text": text}
        with self.store() as store:
            store.note_step(1, "coder", *(seat or SEAT).values(), text)

    def park_idle(self, text="Waiting on: operator"):
        self.park(text)
        self.event("stop")

    def expect_wakes(self, count):
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [WAKE] * count)

    def listed(self):
        ticket = self.tracking.rows[0]
        with self.store() as store:
            _, questions = question_sample(store, store.list_leases(), None, self.clock.now)
        return [decision["text"] for decision in operator_decisions(
            ticket | {"leases": self.leases()}, questions[1], wait_reasons(ticket))]

    def restart_loop(self):
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
                         clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=quiet_pull)

    def test_a_ruling_before_the_recorded_wait_wakes_once_across_checks_and_a_loop_restart(self):
        self.ask("msg_1")
        self.rule()
        self.park_idle()
        self.check()
        self.restart_loop()
        self.expect_wakes(1)
        self.restart_loop()
        self.expect_wakes(1)

    def test_a_ruling_after_the_recorded_wait_wakes_once(self):
        self.ask("msg_1")
        self.park_idle()
        self.expect_wakes(0)
        self.rule()
        self.expect_wakes(1)

    def test_a_reply_that_closes_the_question_after_the_ruling_is_the_only_wake(self):
        self.ask("msg_1", reply=False)
        self.rule()
        self.park_idle()
        self.expect_wakes(0)
        self.reply("msg_1")
        self.expect_wakes(1)

    def test_a_reparked_question_gets_the_ruling_posted_after_its_forwarding_reply(self):
        self.park()
        self.ask("msg_1", reply=False)
        self.event("stop")
        self.reply("msg_1")
        self.expect_wakes(1)
        self.event("prompt")
        self.rule()
        self.park_idle()
        self.expect_wakes(2)

    def test_a_failed_send_of_an_early_ruling_retries(self):
        self.ask("msg_1")
        self.rule()
        self.park_idle()
        self.orcas["mac"].fail_next("send_text")
        self.expect_wakes(1)
        self.clock.now += 61
        self.expect_wakes(2)
        self.expect_wakes(2)

    def test_an_answered_question_does_not_reach_back_for_a_later_wait_with_the_same_text(self):
        self.ask("msg_1")
        self.rule()
        self.park_idle()
        self.expect_wakes(1)
        self.event("prompt")
        self.rule()
        self.park_idle()
        self.expect_wakes(1)
        self.event("prompt")
        self.ask("msg_2")
        self.rule("Ruling: proceed with msg_2.")
        self.park_idle()
        self.expect_wakes(2)

    def test_a_worker_that_resumed_after_its_answer_does_not_match_the_old_question(self):
        self.ask("msg_1")
        self.rule()
        self.park("Applying the answer")
        self.park_idle()
        self.expect_wakes(0)

    def test_a_question_still_open_survives_other_work_until_the_wait(self):
        self.ask("msg_1", reply=False)
        self.park("Fixing lint while the question is open")
        self.reply("msg_1")
        self.rule()
        self.park_idle()
        self.expect_wakes(1)

    def test_unrelated_and_untrusted_rulings_before_the_wait_are_ignored(self):
        self.ask("msg_1")
        self.rule(author="NONE")
        self.rule("Ruling: keep the scope to the loop.")
        self.rule("Ruling: msg_9 and msg_10 may proceed.")
        self.rule("Proceed with msg_1.")
        self.park_idle()
        self.expect_wakes(0)
        self.rule("Ruling: proceed.")
        self.expect_wakes(1)

    def test_an_unnamed_ruling_never_becomes_an_answer_after_the_other_question_settles(self):
        self.ask("msg_1")
        self.ask("msg_2")
        self.rule("Ruling: proceed.")
        self.park_idle()
        self.expect_wakes(0)
        self.event("prompt")
        self.rule("Ruling: proceed with `msg_2`.")
        self.park_idle()
        self.expect_wakes(1)
        self.event("prompt")
        self.park_idle()
        self.restart_loop()
        self.expect_wakes(1)

    def test_a_queued_ruling_dropped_by_a_wait_for_a_new_question_stays_dropped(self):
        self.ask("msg_1")
        self.rule()
        self.park_idle()
        self.check()
        self.assertEqual(self.leases()[0].wake["state"], "pending")
        self.event("prompt")
        self.ask("msg_2")
        self.park_idle()
        self.expect_wakes(0)
        self.restart_loop()
        self.expect_wakes(0)
        self.assertIsNone(self.leases()[0].wake)
        self.event("prompt")
        self.rule("Ruling: proceed with msg_2.")
        self.park_idle()
        self.expect_wakes(1)
        self.event("prompt")
        self.park_idle()
        self.expect_wakes(1)

    def test_a_queued_ruling_dropped_by_the_same_wait_stays_dropped_and_a_fresh_one_wakes_once(self):
        self.ask("msg_1")
        self.park_idle()
        self.rule()
        self.check()
        self.assertEqual(self.leases()[0].wake["state"], "pending")
        self.park()
        self.expect_wakes(0)
        self.restart_loop()
        self.park()
        self.expect_wakes(0)
        self.assertIsNone(self.leases()[0].wake)
        with self.store() as store:
            self.assertEqual(store.answered_parks(), set())
        self.event("prompt")
        self.rule()
        self.park_idle()
        self.orcas["mac"].fail_next("send_text")
        self.expect_wakes(1)
        self.clock.now += 61
        self.expect_wakes(2)
        self.expect_wakes(2)

    def test_a_wait_that_names_an_earlier_question_takes_only_its_ruling(self):
        self.ask("msg_1")
        self.ask("msg_2")
        self.rule("Ruling: proceed with msg_2.")
        self.park_idle("Waiting on: operator for `msg_1`")
        self.expect_wakes(0)
        self.rule("Ruling: proceed with msg_2 today.")
        self.rule("Ruling: proceed with msg_1 and msg_2.")
        self.expect_wakes(0)
        self.event("prompt")
        self.rule()
        self.park_idle("Waiting on: operator for msg_1")
        self.expect_wakes(1)
        self.event("prompt")
        self.park_idle("Waiting on: operator for msg_2")
        self.check_repeatedly()
        self.expect_wakes(3)

    def test_a_wait_that_names_the_forwarded_copy_takes_the_ruling_for_its_question(self):
        self.ask("msg_1")
        self.ask("msg_2")
        decisions = DecisionsStore(self.accounts.path)
        decisions.add(Decision("msg_1", "question", SEAT["dispatch"], "#1: Merge?", "Merge?", self.clock.now, "msg_fwd"))
        with self.store() as store:
            store.note_forwards(decisions)
        decisions.resolve("msg_1")
        self.rule()
        self.park_idle("Waiting on: operator for msg_fwd")
        self.expect_wakes(1)

    def test_a_wait_that_names_several_or_unknown_questions_takes_no_early_ruling(self):
        self.ask("msg_1")
        self.ask("msg_2")
        self.rule()
        self.rule("Ruling: proceed with msg_2.")
        for named in ("msg_1 and msg_2", "msg_9", "msg_2 or msg_9"):
            with self.subTest(named=named):
                self.park_idle(f"Waiting on: operator for {named}")
                self.rule(f"Ruling: proceed with {named}.")
                self.expect_wakes(0)
                self.assertEqual(self.listed(), [f"Waiting on: operator for {named}"])
                self.event("prompt")
        self.park_idle("Waiting on: operator for msg_1")
        self.expect_wakes(1)

    def test_a_ruling_for_an_earlier_question_does_not_answer_the_wait_for_a_later_one(self):
        self.ask("msg_1")
        self.rule()
        self.ask("msg_2")
        self.park_idle()
        self.expect_wakes(0)

    def test_a_ruling_that_names_two_questions_consumes_neither(self):
        both = "Ruling: proceed with msg_1, defer a decision on msg_2."
        self.ask("msg_1")
        self.ask("msg_2")
        self.rule(both)
        self.park_idle()
        self.expect_wakes(0)
        self.rule(both)
        self.expect_wakes(0)
        self.assertEqual(self.listed(), ["Waiting on: operator (asked in msg_2)"])
        self.event("prompt")
        self.rule("Ruling: proceed with msg_2.")
        self.park_idle()
        self.expect_wakes(1)
        self.assertEqual(self.listed(), [])
        self.event("prompt")
        self.park_idle()
        self.expect_wakes(1)

    def test_a_later_ruling_for_another_question_leaves_the_wait_for_the_latest_listed(self):
        self.ask("msg_1")
        self.ask("msg_2")
        self.park_idle()
        self.rule()
        self.rule("Ruling: proceed with msg_9.")
        self.expect_wakes(0)
        self.assertEqual(self.listed(), ["Waiting on: operator (asked in msg_2)"])
        self.rule("Ruling: proceed with msg_2.")
        self.expect_wakes(1)
        self.assertEqual(self.listed(), [])

    def test_a_correction_that_names_the_answered_question_wakes_the_same_wait_again(self):
        self.ask("msg_1")
        self.park_idle("Waiting on: operator for msg_1")
        self.rule()
        self.expect_wakes(1)
        self.rule("Ruling: msg_1 is off, stop instead.")
        self.expect_wakes(2)
        self.rule("Ruling: msg_1 is on again.")
        self.check()
        self.assertEqual(self.leases()[0].wake["state"], "pending")
        self.event("prompt")
        self.rule()
        self.park_idle()
        self.expect_wakes(2)

    def test_two_questions_are_answered_in_either_order_across_a_restart(self):
        for first, second in (("msg_1", "msg_2"), ("msg_4", "msg_3")):
            with self.subTest(first=first):
                before = len(self.wakes())
                for question in sorted((first, second)):
                    self.ask(question)
                self.park_idle(f"Waiting on: operator for {first}")
                self.rule(f"Ruling: proceed with {first}.")
                self.expect_wakes(before + 1)
                self.event("prompt")
                self.rule(f"Ruling: proceed with {second}.")
                self.restart_loop()
                self.park_idle(f"Waiting on: operator for {second}")
                self.assertEqual(self.listed(), [f"Waiting on: operator for {second} (asked in {second})"])
                self.expect_wakes(before + 2)
                self.assertEqual(self.listed(), [])
                self.rule(f"Ruling: {second} may also merge.")
                self.expect_wakes(before + 3)
                self.event("prompt")

    def test_an_unnamed_wait_does_not_fall_back_to_a_question_passed_over(self):
        self.ask("msg_1")
        self.ask("msg_2")
        self.park_idle("Waiting on: operator for msg_2")
        self.rule("Ruling: proceed with msg_2.")
        self.expect_wakes(1)
        self.event("prompt")
        self.rule()
        self.park_idle()
        self.expect_wakes(1)
        self.assertEqual(self.listed(), ["Waiting on: operator"])
        self.event("prompt")
        self.park("Applying the answer to msg_2")
        self.park_idle("Waiting on: operator for msg_1")
        self.expect_wakes(2)

    def test_an_unnamed_answer_settles_the_question_of_its_wait(self):
        self.ask("msg_1")
        self.park_idle("Waiting on: operator for msg_1")
        self.rule("Ruling: proceed.")
        self.expect_wakes(1)
        self.rule("Ruling: msg_1 is off, stop instead.")
        self.expect_wakes(2)
        self.event("prompt")
        self.rule("Ruling: msg_1 is on again.")
        self.park_idle()
        self.restart_loop()
        self.expect_wakes(2)
        self.assertEqual(self.listed(), ["Waiting on: operator"])

    def test_an_unnamed_ruling_does_not_settle_a_question_asked_after_it(self):
        self.park()
        self.rule("Ruling: proceed.")
        self.ask("msg_1")
        self.event("stop")
        self.expect_wakes(1)
        self.event("prompt")
        self.rule()
        self.park_idle()
        self.expect_wakes(2)

    def test_a_wait_that_names_an_answered_question_takes_a_fresh_ruling(self):
        self.ask("msg_1")
        self.park_idle()
        self.rule()
        self.expect_wakes(1)
        self.event("prompt")
        self.park_idle("Waiting on: operator for msg_1")
        self.expect_wakes(1)
        self.rule("Ruling: msg_1 covers the follow-up too.")
        self.expect_wakes(2)

    def test_a_ruling_that_cites_a_message_answers_a_wait_without_a_question(self):
        self.park_idle()
        self.rule("Ruling: proceed as in msg_9.")
        self.expect_wakes(1)

    def test_a_ruling_that_names_the_forwarded_message_answers_its_question(self):
        decisions = DecisionsStore(self.accounts.path)
        self.ask("msg_1", reply=False)
        decisions.add(Decision("msg_1", "question", SEAT["dispatch"], "#1: Merge?", "Merge?", self.clock.now, "msg_fwd",
                               "The operator will rule on the issue."))
        self.restart_loop()
        self.check()
        self.assertEqual(decisions.list_decisions(), [])
        self.rule("Ruling: proceed with msg_fwd.")
        self.park_idle()
        self.expect_wakes(1)

    def test_a_ruling_in_the_same_second_as_the_reply_prompt_does_not_wake_again_on_a_repark(self):
        self.clock.now = float(int(self.clock.now) + 1)
        self.ask("msg_1", reply=False)
        self.event("stop")
        self.rule(after=2.2)
        self.reply("msg_1", after=0.3)
        self.expect_wakes(1)
        self.event("prompt")
        self.park_idle()
        self.expect_wakes(1)

    def test_a_replacement_that_inherits_the_wait_does_not_inherit_the_early_ruling(self):
        self.ask("msg_1")
        self.rule()
        self.park()
        seat = self.replace_worker()
        self.assertEqual(self.leases()[0].harness["step"]["text"], "Waiting on: operator")
        self.event("stop", **seat)
        self.expect_wakes(0)
        self.rule("Ruling: proceed.")
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_2")])

    def replace_worker(self):
        [lease] = self.leases()
        seat = {"dispatch": "ctx_new_1", "terminal": "term_old_2"}
        self.orcas["mac"].lease_terminals[seat["dispatch"]] = seat["terminal"]
        with self.store() as store:
            self.assertTrue(store.restart_session(lease, replace(lease.session, **seat)))
        return seat

    def test_a_replacement_does_not_match_its_wait_to_the_old_workers_question(self):
        self.ask("msg_1")
        self.rule()
        seat = self.replace_worker()
        self.park(**seat)
        self.event("stop", **seat)
        self.expect_wakes(0)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_new_1")
