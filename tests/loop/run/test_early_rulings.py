from .ruling_case import RulingCase


class EarlyRulingsTest(RulingCase):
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

    def test_a_replacement_does_not_match_its_wait_to_the_old_workers_question(self):
        self.ask("msg_1")
        self.rule()
        seat = self.replace_worker()
        self.park(**seat)
        self.event("stop", **seat)
        self.expect_wakes(0)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_new_1")
