from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from unittest.mock import patch

from fleet.loop.run import Loop, backstop, tells
from fleet.store import open_project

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

    def reply(self, question):
        self.clock.now += 2
        with self.store() as store:
            self.assertEqual(store.question_delivered(question, SEAT["dispatch"]), 1)

    def rule(self, body="Ruling: proceed.", author="OWNER"):
        self.clock.now += 2
        self.ruling(author, self.clock.now, number=1)
        self.tracking.rows[0]["comments"][-1]["body"] = body

    def park(self, text="Waiting on: operator", **seat):
        self.clock.now += 53
        self.tracking.rows[0]["card"]["step"] = {"text": text}
        with self.store() as store:
            store.note_step(1, "coder", *(seat or SEAT).values(), text)

    def park_idle(self):
        self.park()
        self.event("stop")

    def expect_wakes(self, count):
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [WAKE] * count)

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
        self.rule()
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
        self.rule()
        self.ask("msg_1")
        self.rule(author="NONE")
        self.rule("Ruling: msg_9 may proceed.")
        self.rule("Ruling: continue.\nResets: FIX count")
        self.rule("Proceed.")
        self.park_idle()
        self.expect_wakes(0)
        self.rule()
        self.expect_wakes(1)

    def test_an_early_ruling_that_fits_two_questions_waits_for_one_that_names_its_question(self):
        self.ask("msg_1")
        self.ask("msg_2")
        self.rule()
        self.park_idle()
        self.expect_wakes(0)
        self.event("prompt")
        self.rule("Ruling: proceed with `msg_2`.")
        self.park_idle()
        self.expect_wakes(1)

    def test_a_ruling_before_the_second_question_belongs_to_the_first(self):
        self.ask("msg_1")
        self.rule()
        self.ask("msg_2")
        self.park_idle()
        self.expect_wakes(1)

    def test_a_replacement_does_not_match_its_wait_to_the_old_workers_question(self):
        self.ask("msg_1")
        self.rule()
        [lease] = self.leases()
        seat = {"dispatch": "ctx_new_1", "terminal": "term_old_2"}
        self.orcas["mac"].lease_terminals[seat["dispatch"]] = seat["terminal"]
        with self.store() as store:
            self.assertTrue(store.restart_session(lease, replace(lease.session, **seat)))
        self.park(**seat)
        self.event("stop", **seat)
        self.expect_wakes(0)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_new_1")
        self.rule()
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_2")])
