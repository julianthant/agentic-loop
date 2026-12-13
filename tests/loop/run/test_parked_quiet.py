from contextlib import ExitStack
from datetime import datetime, timezone
from functools import partial
from unittest.mock import patch

from fleet.loop.decide import PROMPT_AGE
from fleet.loop.run import backstop, tells
from fleet.store import Decision, DecisionsStore, custody, open_project
from fleet.store.accounts import AccountKey, UsageReading

from .support import LoopCase, row


class ParkedQuietTest(LoopCase):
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

        self.assertTrue(decisions.record_answer("forwarded", "Yes, proceed."))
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
        self.clock.now = self.leases()[0].prompted_at + PROMPT_AGE - 1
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

    def test_operator_wait_wakes_on_a_new_trusted_ruling(self):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.park_step()
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event={"kind": "stop"})
        self.ruling("OWNER", self.clock.now - 1, number=1)
        self.ruling("NONE", self.clock.now + 1, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_ruling_during_generation_wakes_the_next_idle_turn_once(self):
        self.tracking.rows = [row(status="In Progress")]
        self.tracking.rows[0]["card"]["step"] = {"text": "Waiting on: operator"}
        self.open_lease(age=60)
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event={"kind": "prompt"})
        self.check()
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.clock.now += 2
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event={"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_each_ruling_during_generation_wakes_the_next_idle_turn(self):
        self.ruled_wait({"kind": "prompt"})
        self.check()
        for count in (1, 2):
            self.clock.now += 2
            self.ruling("OWNER", self.clock.now, number=1)
            self.check_repeatedly()
            self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * (count - 1))
            self.event({"kind": "stop"})
            self.check_repeatedly()
            self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * count)
            self.event({"kind": "prompt"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)

    def test_each_ruling_wakes_a_coder_that_stays_idle(self):
        self.ruled_wait({"kind": "stop"})
        for count in (1, 2):
            self.clock.now += 2
            self.ruling("OWNER", self.clock.now, number=1)
            self.check_repeatedly()
            self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * count)

    def test_ruling_read_while_the_coder_starts_a_turn_waits_for_the_next_idle_turn(self):
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        read_ticket = backstop.read_ticket
        starts = []

        def start_turn_during_read(row):
            if not starts:
                starts.append(self.event({"kind": "prompt"}))
            return read_ticket(row)

        with patch.object(backstop, "read_ticket", side_effect=start_turn_during_read):
            self.check()
        self.assertEqual(len(starts), 1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.event({"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_a_wake_displaced_before_its_prompt_is_sent_waits_for_the_next_idle_turn(self):
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check()
        self.assertEqual(self.wakes(), [])
        self.event({"kind": "prompt"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.event({"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_a_queued_ruling_prompt_is_not_contested_by_another_wake(self):
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        with patch.object(backstop, "_wake_later", wraps=backstop._wake_later) as wake, patch.object(tells, "prompt", return_value=None):
            self.check()
            self.assertEqual(wake.call_count, 1)
            self.check()
            self.assertEqual(wake.call_count, 1)
        self.check()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_a_new_park_drops_a_queued_ruling_wake_from_the_old_park(self):
        self.enterContext(self.loop_clock())
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check()
        self.assertEqual(self.wakes(), [])
        self.repark_and_expect_only_fresh_wakes(before=0)

    def test_a_new_park_drops_a_sent_ruling_wake_from_the_old_park(self):
        self.enterContext(self.loop_clock())
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])
        self.repark_and_expect_only_fresh_wakes(before=1)

    def loop_clock(self):
        stores = ExitStack()
        for module in (backstop, tells):
            stores.enter_context(patch.object(module, "open_project", partial(open_project, clock=self.clock)))
        return stores

    def repark_and_expect_only_fresh_wakes(self, *, before):
        self.clock.now += 1
        self.park_step()
        self.check_repeatedly()
        self.clock.now += PROMPT_AGE + 1
        self.accounts.record_pass({AccountKey("mac", "codex", "acct-mac"): UsageReading(self.clock.now, ())},
                                  now=self.clock.now)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * before)
        self.assertEqual(self.leases()[0].restarts, 0)
        for count in (1, 2):
            self.clock.now += 2
            self.ruling("OWNER", self.clock.now, number=1)
            self.check_repeatedly()
            self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * (before + count))

    def test_a_failed_ruling_prompt_retries_after_a_renewal_during_the_send(self):
        self.failed_ruling_send(lambda: self.renew())

    def test_a_failed_ruling_prompt_retries_after_a_turn_change_during_the_send(self):
        self.failed_ruling_send(lambda: self.event({"kind": "prompt"}), then=lambda: self.event({"kind": "stop"}))

    def failed_ruling_send(self, during, then=None):
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        orca = self.orcas["mac"]
        send, interleaved = orca.send_text, []

        def fail_after(terminal, text):
            if not interleaved:
                interleaved.append(during())
                orca.fail_next("send_text")
            return send(terminal, text)

        with patch.object(orca, "send_text", side_effect=fail_after):
            self.check_repeatedly()
        self.assertEqual(len(interleaved), 1)
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])
        if then:
            then()
        self.clock.now += 61
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)

    def renew(self):
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1")

    def test_parking_again_with_the_same_step_ignores_a_ruling_from_before_the_new_park(self):
        self.ruled_wait({"kind": "stop"})
        self.check()
        self.event({"kind": "prompt"})
        self.park_step("Applying the earlier answer")
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.clock.now += 2
        self.park_step()
        self.event({"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_distinct_rulings_after_a_real_repark_each_wake_once(self):
        self.ruled_wait({"kind": "stop"})
        self.check()
        self.event({"kind": "prompt"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.clock.now += 2
        self.park_step()
        self.event({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.ruling("MEMBER", self.clock.now, number=1)
        self.ruling("OWNER", self.clock.now + 1, number=1)
        self.clock.now += 2
        self.check_repeatedly()
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 3)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 3)

    def test_a_park_recorded_during_the_first_issue_read_ignores_an_older_ruling(self):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.event({"kind": "stop"})
        self.ruling("OWNER", self.clock.now, number=1)
        self.clock.now += 2
        self.tracking.rows[0]["card"]["step"] = {"text": "Waiting on: operator"}
        decision_issue = backstop.decision_issue
        parks = []

        def park_during_read(*args, **kwargs):
            if not parks:
                parks.append(self.park_step())
            return decision_issue(*args, **kwargs)

        with patch.object(backstop, "decision_issue", side_effect=park_during_read):
            self.check()
        self.assertEqual(len(parks), 1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_a_wait_first_seen_during_generation_counts_a_ruling_already_posted(self):
        self.ruling_before_first_sight(seen_unparked=False)

    def test_a_wait_set_after_an_unparked_check_counts_a_ruling_already_posted(self):
        self.ruling_before_first_sight(seen_unparked=True)

    def ruling_before_first_sight(self, *, seen_unparked):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.event({"kind": "prompt"})
        if seen_unparked:
            self.check()
        self.clock.now += 2
        self.park_step()
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])
        self.event({"kind": "stop"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def test_each_distinct_ruling_between_checks_wakes_once(self):
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.ruling("MEMBER", self.clock.now, number=1)
        self.ruling("OWNER", self.clock.now + 1, number=1)
        self.clock.now += 2
        self.check_repeatedly()
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 3)
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 3)

    def test_a_replayed_ruling_id_wakes_only_once(self):
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        self.check_repeatedly()
        comments = self.tracking.rows[0]["comments"]
        comments.append(comments[0] | {"created_at": datetime.fromtimestamp(self.clock.now + 5, timezone.utc).isoformat()})
        self.clock.now += 10
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")])

    def ruled_wait(self, event):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.park_step()
        self.event(event)

    def park_step(self, text="Waiting on: operator"):
        self.tracking.rows[0]["card"]["step"] = {"text": text}
        with open_project(self.project.database, clock=self.clock) as store:
            store.note_step(1, "coder", "ctx_old_1", "term_old_1", text)

    def event(self, event):
        self.clock.now += 1
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", dispatch="ctx_old_1", terminal="term_old_1", event=event)

    def test_failed_prompt_retries_without_restarting(self):
        self.park({"kind": "stop"})
        self.orcas["mac"].fail_next("send_text")
        self.check()
        self.assertIsNone(self.leases()[0].prompted_at)
        self.clock.now += 61
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [("send_text", "term_old_1")] * 2)
        self.assertIsNotNone(self.leases()[0].prompted_at)

    def test_answer_during_generation_leaves_the_coder_alone(self):
        self.park({"kind": "prompt"})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])

    def test_answer_during_tool_use_leaves_the_coder_alone(self):
        self.park({"kind": "tool-start", "id": "work", "timeout": 120})
        self.check_repeatedly()
        self.assertEqual(self.wakes(), [])

    def check_repeatedly(self):
        for _ in range(4):
            self.check()

    def ruling(self, author, at, number=4):
        comments = self.tracking.rows[number - 1].setdefault("comments", [])
        comments.append({
            "id": 1000 * number + len(comments), "author_association": author, "body": "Ruling: proceed.",
            "created_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
        })

    def wakes(self):
        terminals = {f"term_old_{number}" for number in range(1, 5)}
        return [(verb, target) for verb, fields in self.orcas["mac"].calls
                if verb in ("send_text", "send_mail", "stop_worker")
                and (target := fields.get("to", fields.get("terminal"))) in terminals]
