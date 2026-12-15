from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from unittest.mock import patch

from fleet.loop.decide import PROMPT_AGE
from fleet.loop.run import backstop, tells
from fleet.store import open_project
from fleet.store.accounts import AccountKey, UsageReading

from .parked import ParkedCase
from .support import row


class RulingWakesTest(ParkedCase):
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
        submit = self.jobs.submit
        pending = []

        def defer_wake(key, work, **options):
            if key == (self.project.repository, "wait wake", 1):
                pending.append(work)
                return True
            return submit(key, work, **options)

        with patch.object(self.jobs, "submit", defer_wake):
            self.check()
        [wake] = pending
        read_ticket = backstop.read_ticket
        starts = []

        def start_turn_during_read(row):
            if not starts:
                starts.append(self.event({"kind": "prompt"}))
            return read_ticket(row)

        with patch.object(backstop, "read_ticket", side_effect=start_turn_during_read):
            wake()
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

    def test_a_different_park_after_the_fresh_read_ignores_the_old_ruling(self):
        self.enterContext(self.loop_clock())
        self.ruled_wait({"kind": "stop"})
        self.clock.now += 2
        self.ruling("OWNER", self.clock.now, number=1)
        decision_issue = backstop.decision_issue
        parks = []

        def park_after_wake_read(*args, **kwargs):
            issue = deepcopy(decision_issue(*args, **kwargs))
            if "screen" not in kwargs and not parks:
                self.clock.now += 2
                parks.append(self.park_step("Waiting on: approval"))
            return issue

        with patch.object(backstop, "decision_issue", side_effect=park_after_wake_read):
            self.check()
        self.assertEqual(len(parks), 1)
        self.expect_only_fresh_wakes(before=0)

    def repark_and_expect_only_fresh_wakes(self, *, before):
        self.clock.now += 1
        self.park_step()
        self.expect_only_fresh_wakes(before=before)

    def expect_only_fresh_wakes(self, *, before):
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
