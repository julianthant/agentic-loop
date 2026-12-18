from fleet.loop.mail.settle import settle_by_hand
from fleet.store import Decision, DecisionsStore

from .ruling_case import SEAT, WAKE, RulingCase


class RulingQuestionsTest(RulingCase):
    def test_a_worker_that_resumed_after_its_answer_does_not_match_the_old_question(self):
        self.ask("msg_1")
        self.rule()
        self.park("Applying the answer")
        self.park_idle()
        self.expect_wakes(0)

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
                self.rule("Ruling: proceed.")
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

    def test_the_sent_one_of_two_queued_rulings_settles_the_question(self):
        self.ask("msg_1")
        self.park_idle()
        self.rule()
        self.rule("Ruling: msg_1 needs a second look.")
        self.check()
        self.assertEqual(self.wakes(), [])
        self.check()
        self.assertEqual(self.wakes(), [WAKE])
        self.assertEqual(self.leases()[0].wake["state"], "pending")
        self.event("prompt")
        self.rule("Ruling: msg_1 is off, stop instead.")
        self.park_idle()
        self.assertEqual(self.listed(), ["Waiting on: operator"])
        self.restart_loop()
        self.expect_wakes(1)
        self.assertEqual(self.listed(), ["Waiting on: operator"])
        self.rule("Ruling: proceed.")
        self.expect_wakes(2)

    def test_an_unnamed_ruling_answers_a_wait_that_names_the_forwarded_copy(self):
        self.ask("msg_1")
        with self.store() as store, store._transaction():
            store._connection.execute("UPDATE coder_questions SET forward_id = 'msg_fwd'")
        self.park_idle("Waiting on: operator for msg_fwd")
        self.rule("Ruling: proceed.")
        self.expect_wakes(1)
        self.assertEqual(self.listed(), [])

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
        decisions.add(Decision("msg_1", "question", SEAT["dispatch"], "#1: Merge?", "Merge?", self.clock.now, "msg_fwd"))
        with self.assertRaisesRegex(ValueError, "fleet decisions answer"):
            settle_by_hand(decisions, "msg_1", "deferred", self.logs.append)
        self.assertTrue(decisions.answer_question("msg_1", "The operator will rule on the issue.") == "answered")
        orca = self.orcas["mac"]
        orca.fail_next("reply")
        self.check()
        with self.store() as store:
            self.assertEqual(store.question_ids(self.leases()[0]), (set(), {"msg_1"}))
        with self.assertRaisesRegex(ValueError, "fleet decisions answer"):
            settle_by_hand(decisions, "msg_1", "retry", self.logs.append)
        self.restart_loop()
        self.check()
        self.assertEqual(decisions.list_decisions(), [])
        self.rule("Ruling: proceed with msg_fwd.")
        self.park_idle()
        self.expect_wakes(1)

        first, retry = [fields for name, fields in orca.calls if name == "reply"]
        self.assertEqual(first, retry)
        self.assertEqual(retry["message_id"], "msg_1")
        self.assertTrue(retry["body"].endswith("The operator will rule on the issue."))
