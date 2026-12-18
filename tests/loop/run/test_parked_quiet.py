from unittest.mock import patch

from fleet.loop.decide import PROMPT_AGE
from fleet.store import Decision, DecisionsStore, custody, open_project
from fleet.store.accounts import AccountKey, UsageReading

from .parked import ParkedCase
from .support import REPO, row


class ParkedQuietTest(ParkedCase):
    def test_only_self_citations_allow_a_wake_when_the_listed_blocker_closes(self):
        self.tracking.rows = [row(number, status="In Progress") for number in range(1, 6)]
        details = ("See the #1 brief.", f"See https://github.com/{REPO}/issues/2#issuecomment-123.",
                   "The #3 brief also requires #5.")
        for number, detail in enumerate(details, 1):
            self.tracking.rows[number - 1]["card"]["step"] = {"text": f"Waiting on: ticket:4. {detail}"}
            self.open_lease(age=0, issue=number)

        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.tracking.rows[3]["state"] = "closed"
        self.tracking.rows[4]["state"] = "closed"
        self.check_repeatedly()
        self.assertCountEqual(self.wakes(), [("send_mail", "term_old_1"), ("send_mail", "term_old_2")])

    def test_rounds_stay_quiet_until_their_own_wait_changes(self):
        waits = ("issue:5", "custody", "operator", "ruling")
        self.tracking.rows = [row(number, status="In Progress") for number in range(1, 7)]
        for number, reason in enumerate(waits, 1):
            self.tracking.rows[number - 1]["card"]["step"] = {"text": f"Waiting on: {reason}"}
            self.open_lease(age=0, issue=number)
        self.open_lease(age=0, issue=6)
        decisions = DecisionsStore(self.accounts.path)
        decisions.add(Decision("q", "question", "ctx_old_3", "#3: Is proof ready?", "Is proof ready?",
                               self.clock.now, forward_id="forwarded"))
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_question("q", "ctx_old_3")
            for number in (6, 2):
                custody.take(store, "window", number, dispatch=f"ctx_old_{number}", terminal=f"term_old_{number}")
            for number in range(1, 5):
                store.update_lease(number, "coder", dispatch=f"ctx_old_{number}", terminal=f"term_old_{number}",
                                   event={"kind": "stop"})

        self.loop.progress_window = 30
        self.ruling("OWNER", self.clock.now - 60)
        self.check()
        self.clock.now += 31
        self.ruling("NONE", self.clock.now)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])

        dependency = self.tracking.rows[4]
        still_open = dict(dependency)
        dependency["state"] = "closed"
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            return still_open if number == 5 else fresh_issue(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_mail", "term_old_1")])

        with open_project(self.project.database, clock=self.clock) as store:
            custody.release(store, "window", 6, dispatch="ctx_old_6", terminal="term_old_6")
        self.check_repeatedly()
        self.assertEqual(self.wakes()[1:], [("send_mail", "term_old_2")])

        self.assertEqual(decisions.answer_question("q", "Yes, proceed."), "answered")
        self.check_repeatedly()
        replies = [fields for verb, fields in self.orcas["mac"].calls if verb == "reply"]
        self.assertEqual(len(replies), 1)
        self.assertIn("Yes, proceed.", replies[0]["body"])
        self.assertEqual(self.wakes()[2:], [("send_text", "term_old_3")])

        self.clock.now += 1
        self.ruling("MEMBER", self.clock.now)
        withdrawn = self.tracking.rows[3] | {"comments": []}
        with patch.object(self.tracking, "fresh_issue", side_effect=lambda repo, n: withdrawn if n == 4 else fresh_issue(repo, n)):
            self.check_repeatedly()
            self.assertEqual(self.wakes()[2:], [("send_text", "term_old_3")])
        self.check_repeatedly()
        self.assertEqual(self.wakes()[2:], [("send_text", "term_old_3"), ("send_text", "term_old_4")])

    def park(self, event):
        self.tracking.rows = [row(status="In Progress")]
        self.tracking.rows[0]["card"]["step"] = {"text": "Waiting on: operator"}
        self.open_lease(age=60)
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event=event)
            store.open_question("q", "ctx_old_1")
            store.question_delivered("q", "ctx_old_1")

    def test_unanswered_prompt_restarts_once_from_progress(self):
        self.park({"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])
        self.clock.now = self.leases()[0].wake["sent_at"] + PROMPT_AGE - 1
        self.check()
        self.assertEqual(self.leases()[0].restarts, 0)
        self.clock.now += 2
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
        self.check_repeatedly()
        self.assertEqual(self.leases()[0].restarts, 1)
        [start] = [fields for verb, fields in self.orcas["mac"].calls if verb == "start_worker"]
        self.assertIn("then " + str(self.dir / "roadmap/tickets/1/progress.md"), start["brief"])

    def test_replaying_delivery_and_renewing_do_not_repeat_a_wake(self):
        self.park({"kind": "stop"})
        self.check_repeatedly()
        with open_project(self.project.database, clock=self.clock) as store:
            store.question_delivered("q", "ctx_old_1")
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1")
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_question("next", "ctx_old_1")
            store.question_delivered("next", "ctx_old_1")
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)

    def test_each_answer_delivered_before_a_check_gets_its_own_prompt(self):
        self.park_with_two_answers()
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)
        with open_project(self.project.database, clock=self.clock) as store:
            store.question_delivered("q", "ctx_old_1")
            store.question_delivered("next", "ctx_old_1")
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)

    def test_a_failed_prompt_keeps_every_undelivered_answer(self):
        self.park_with_two_answers()
        self.orcas["mac"].fail_next("send_text")
        self.check()
        self.clock.now += 61
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 3)

    def test_a_new_turn_defers_every_waiting_answer_prompt_until_idle(self):
        self.park_with_two_answers()
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event={"kind": "prompt"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])

        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event={"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)

    def park_with_two_answers(self):
        self.park({"kind": "stop"})
        with open_project(self.project.database, clock=self.clock) as store:
            store.open_question("next", "ctx_old_1")
            store.question_delivered("next", "ctx_old_1")

    def test_failed_prompt_retries_without_restarting(self):
        self.park({"kind": "stop"})
        self.orcas["mac"].fail_next("send_text")
        self.check()
        self.assertIsNone(self.leases()[0].wake["sent_at"])
        self.clock.now += 61
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)
        self.assertIsNotNone(self.leases()[0].wake["sent_at"])

    def test_answer_during_generation_leaves_the_coder_alone(self):
        self.park({"kind": "prompt"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])

    def test_answer_during_tool_use_leaves_the_coder_alone(self):
        self.park({"kind": "tool-start", "id": "work", "timeout": 120})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
