from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.run.backstop import publish_backstop, round_waits
from fleet.store import Decision, LeaseSession, open_project
from fleet.store.landing import GATE_DONE
from fleet.tracking.api import Project, Tracking

from .fakes import FakePoller

REPO = "team/project"
REF = {"repository": "team/other", "number": 9}


class AttentionTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.poller = FakePoller()
        self.sources = self.poller.snapshot(REPO)
        self.poller.snapshot = lambda repo: self.sources
        self.row = self.sources["issues"]["data"][7]
        self.row.update(state="open", labels=[{"name": "wait:operator"}])
        self.detail = self.sources["issue_details"]["data"][7]
        self.card = self.detail["cards"][0]
        self.card.update(stage={"name": "Needs you"}, step={"text": "Waiting on: operator"})
        self.tracking = Tracking({REPO: Project(root / "project.sqlite3")}, self.poller,
                                 accounts_database=root / "accounts.sqlite3")
        self.store = self.enterContext(open_project(self.tracking.project(REPO).database))
        self.session = LeaseSession("worker", "pane", "local", "", "codex/model/high", "normal")
        self.store.open_lease(7, "coder", repository=REPO, stage="Coding", session=self.session)

    def ask(self, name, *, link=False):
        self.store.open_question(name, "worker")
        self.tracking.decisions.add(Decision(name, "question", "worker", "Question", name + "?", 1, "forward-" + name))
        if link:
            self.store.settle_hold(7, self.store.begin_link(7, name), True)

    def attention(self):
        listed = self.tracking.read("issues", REPO, None)["data"][0]["attention"]
        self.assertEqual(self.tracking.read("issues", REPO, 7)["data"]["attention"], listed)
        events = dict(self.tracking.event_sources())
        self.assertEqual(events["issues", REPO][0]["attention"], listed)
        return listed

    def block(self):
        self.detail["blocked_by"] = [{"repository": {"nameWithOwner": "Team/Other"}, "number": 9, "state": "OPEN"}]

    def test_linked_answer_survives_failed_wake_and_redirects_to_the_open_dependency(self):
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        self.ask("first", link=True)
        self.assertEqual(self.attention()["state"], "operator")
        self.tracking.decisions.answer_question("first", "Use the existing design.")
        answer = self.attention()
        self.assertEqual((answer["state"], answer["delivery"], answer["decisions"]), ("answered", "relay", []))
        self.store.question_delivered("first", "worker")
        [lease] = self.store.list_leases()
        token = self.store.claim_answer_prompt(lease)
        self.assertIsNotNone(token)
        self.store.finish_answer_prompt(token, sent=False)
        self.assertEqual(self.attention()["delivery"], "pending")
        self.block()
        waiting = self.attention()
        self.assertEqual((waiting["state"], waiting["blockers"], waiting["decisions"]), ("waiting", [REF], []))
        self.assertEqual(waiting["delivery"], "pending")

    def test_new_mail_and_independent_hold_do_not_inherit_a_previous_answer(self):
        self.block()
        self.ask("first", link=True)
        self.store.question_delivered("first", "worker")
        self.ask("second")
        self.ask("third")
        self.assertEqual((self.attention()["state"], self.attention()["decisions"]),
                         ("operator", [{"id": "second", "text": "second?"}, {"id": "third", "text": "third?"}]))
        self.store.settle_hold(7, self.store.begin_link(7, "third"), True)
        self.assertEqual(self.attention()["decisions"], [{"id": "third", "text": "third?"}])
        self.store.hold_answer("third", "worker", "Saved reply")
        self.assertEqual(self.attention()["delivery"], "saved")
        self.store.settle_hold(7, self.store.begin_operator_hold(7), True)
        attention = self.attention()
        self.assertEqual(attention["state"], "operator")
        self.assertEqual(len(attention["decisions"]), 1)
        self.assertEqual(attention["blockers"], [REF])
        self.assertEqual(self.tracking.waiting(REPO)[7]["questions"], [{"id": "second", "text": "second?"}])

    def test_replaced_asker_and_unsettled_hold_do_not_prove_resolution(self):
        self.ask("old", link=True)
        self.store.question_delivered("old", "worker")
        self.assertEqual(self.attention()["state"], "answered")
        [lease] = self.store.list_leases()
        self.store.restart_session(lease, replace(self.session, dispatch="other", terminal="next"))
        self.assertEqual(self.attention()["state"], "unknown")
        self.store.begin_operator_hold(7)
        self.assertEqual(self.attention()["state"], "unknown")

    def test_explicit_gate_and_hold_survive_a_blocker_but_not_merge_or_close(self):
        reason = "gate pending: copy proof (head 0123456789)"
        self.row["labels"] = []
        self.card["step"]["text"] = "gate pending: operator preview (head 0123456789)"
        self.park(reason)
        self.assertTrue(self.store.enter_landing(self.store.ticket_round(REPO, 7), "landing", head="0123456789" * 4))
        self.assertEqual(self.attention()["state"], "none")
        self.assertTrue(self.store.settle_landing(self.store.ticket_round(REPO, 7), "landing",
                                                  notes=f"{GATE_DONE} 100", blocked=reason))
        gate = [{"id": f"gate:{reason}", "text": reason}]
        self.assertEqual(self.attention()["decisions"], gate)
        self.block()
        self.assertEqual(self.attention(), {"state": "operator", "decisions": gate, "blockers": [REF], "delivery": None})
        self.store.settle_hold(7, self.store.begin_operator_hold(7), True)
        attention = self.attention()
        self.assertEqual(attention["state"], "operator")
        self.assertEqual(len({item["id"] for item in attention["decisions"]}), 2)
        self.row["state"] = "closed"
        self.assertEqual(self.attention()["decisions"], [])
        self.row["state"] = "open"
        self.detail["pull_requests"] = [{"repository": {"nameWithOwner": REPO}, "number": 8, "state": "MERGED"}]
        self.assertEqual(self.attention()["state"], "none")

    def test_a_current_park_answer_cannot_clear_the_next_wait(self):
        self.card["stage"]["name"] = "Waiting"
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        self.ask("first")
        self.store.question_delivered("first", "worker")
        self.assertEqual(self.attention()["state"], "answered")
        self.resume_after_wake()
        [lease] = self.store.list_leases()
        self.assertIsNone(lease.wake)
        self.assertEqual(self.attention(), {"state": "answered", "decisions": [], "blockers": [], "delivery": None})
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.assertEqual(self.attention()["state"], "operator")

    def resume_after_wake(self):
        [lease] = self.store.list_leases()
        token = self.store.claim_answer_prompt(lease)
        self.assertIsNotNone(token)
        self.store.finish_answer_prompt(token, sent=True)
        self.assertEqual(self.attention()["delivery"], "sent")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane",
                                event={"kind": "tool-start", "id": "read", "timeout": 60})

    def test_ruling_stays_answered_while_the_worker_acts_on_it(self):
        self.card["stage"]["name"] = "Waiting"
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        [lease] = self.store.list_leases()
        with self.store.question_admission():
            self.store.queue_ruling(lease, 123)
        self.resume_after_wake()
        self.assertEqual(self.attention()["state"], "answered")

    def own_question(self, name):
        owner = {"dispatch": "worker", "terminal": "pane"}
        self.assertTrue(self.store.open_owned_question(f"ask:{name}", 7, "coder", **owner))
        self.assertTrue(self.store.finish_owned_question(f"ask:{name}", 7, "coder", "worker", "pane", name))
        self.store.question_delivered(name, "worker")

    def test_an_early_ruling_clears_the_wait_and_the_next_question_shows_again(self):
        self.card["stage"]["name"] = "Waiting"
        self.own_question("msg_1")
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        self.assertEqual(self.attention()["decisions"], [
            {"id": "wait:Waiting on: operator", "text": "Waiting on: operator (asked in msg_1)"}])
        [lease] = self.store.list_leases()
        with self.store.question_admission():
            self.store.queue_ruling(lease, 123, ["msg_1"])
        self.assertEqual(self.attention(), {"state": "answered", "decisions": [], "blockers": [], "delivery": "pending"})
        self.resume_after_wake()
        self.assertEqual(self.attention(), {"state": "answered", "decisions": [], "blockers": [], "delivery": None})
        self.own_question("msg_2")
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.assertEqual(self.attention()["decisions"], [
            {"id": "wait:Waiting on: operator", "text": "Waiting on: operator (asked in msg_2)"}])

    def test_a_wait_for_a_new_question_shows_after_a_queued_ruling_for_the_previous_one(self):
        self.card["stage"]["name"] = "Waiting"
        self.own_question("msg_1")
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        with self.store.question_admission():
            self.store.queue_ruling(self.store.list_leases()[0], 123, ["msg_1"])
        self.assertEqual(self.attention()["delivery"], "pending")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "prompt"})
        self.own_question("msg_2")
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.assertEqual(self.attention(), {"state": "operator", "blockers": [], "delivery": None, "decisions": [
            {"id": "wait:Waiting on: operator", "text": "Waiting on: operator (asked in msg_2)"}]})

    def test_a_wait_shows_the_question_it_names(self):
        self.card["stage"]["name"] = "Waiting"
        self.own_question("msg_1")
        self.own_question("msg_2")
        for named, shown in (("msg_1 and msg_2", ""), ("msg_9", ""), ("msg_1", " (asked in msg_1)"),
                             ("msg_2", " (asked in msg_2)")):
            with self.subTest(named=named):
                step = f"Waiting on: operator for {named}"
                self.card["step"]["text"] = step
                self.store.note_step(7, "coder", "worker", "pane", step)
                self.assertEqual(self.attention()["decisions"], [{"id": f"wait:{step}", "text": step + shown}])

    def test_repeated_step_for_the_same_answer_does_not_hide_a_new_question(self):
        self.card["stage"]["name"] = "Waiting"
        with patch.object(self.store, "_clock", return_value=100):
            self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
            self.ask("first", link=True)
            self.store.hold_answer("first", "worker", "Use the first option")
        with patch.object(self.store, "_clock", return_value=177):
            self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
            self.assertEqual(self.tracking.waiting(REPO)[7]["questions"], [])
            self.assertEqual(self.attention()["delivery"], "saved")
            self.assertEqual(self.attention()["decisions"], [])
            self.store.question_delivered("first", "worker")
            self.assertEqual(self.attention()["state"], "answered")
            self.ask("second", link=True)
            self.assertEqual(self.attention()["decisions"], [{"id": "second", "text": "second?"}])

    def park(self, reason):
        self.card["stage"]["name"] = "Waiting"
        self.store.complete_round(REPO, 7, dispatch="worker", terminal="pane", branch="task/x", worktree="work",
                                  blocked=reason)

    def test_only_the_settled_round_and_step_match_the_backstop_receipt(self):
        self.park("Waiting on: operator")
        state = self.store.ticket_round(REPO, 7)
        waits = round_waits([self.row | {"card": self.card}], {7: state}, [])
        flag = {"issue": 7, "tier": state.tier, "condition": "ci-round", "reason": state.blocked, "at": state.updated_at}
        publish_backstop(self.tracking.accounts, REPO, [flag], waits=waits)
        [decision] = self.tracking.decisions.list_decisions()
        self.tracking.decisions.settle_stranded({decision.message_id: None}, time())
        self.block()
        self.assertEqual(self.attention()["state"], "waiting")
        self.card["step"]["text"] = "Waiting on: operator to choose a new base"
        self.assertEqual(self.attention()["state"], "operator")

    def test_only_fresh_tracked_dependencies_can_confirm_a_saved_wait(self):
        self.park("Waiting on: ticket:9")
        self.row["labels"] = []
        self.card["step"]["text"] = "Waiting on: ticket:9"
        self.assertEqual(self.attention()["state"], "unknown")
        self.sources["issues"]["data"][9] = {"number": 9, "state": "open"}
        with patch.object(self.poller, "issue", side_effect=AssertionError("unexpected network read")):
            self.assertEqual(self.attention()["blockers"], [{"repository": REPO, "number": 9}])
            self.sources["issues"]["data"][9]["state"] = "closed"
            self.assertEqual(self.attention()["blockers"], [])
            self.sources["issues"]["data"][9]["state"] = "open"
            self.sources["issues"]["stale"] = True
            self.sources["issues"]["restored"] = True
            self.assertEqual(self.attention()["state"], "stale")

    def test_stale_links_and_unknown_mail_are_not_confirmation(self):
        self.block()
        self.card["stage"]["name"] = "Waiting"
        self.card["step"]["text"] = "Waiting for #9"
        self.assertEqual(self.attention()["state"], "waiting")
        self.detail["blocked_by_stale"] = True
        self.assertEqual(self.attention()["state"], "stale")
        self.detail["blocked_by_stale"] = False
        self.store.open_question("missing", "worker")
        self.assertEqual(self.attention()["state"], "unknown")

    def test_saved_dependency_supersedes_a_leftover_card_step_without_a_worker(self):
        self.park("Waiting on: ticket:Team/Other#9")
        self.block()
        self.assertEqual(self.attention()["state"], "waiting")
        self.assertEqual(self.attention()["blockers"], [REF])

    def test_an_unrelated_reply_cannot_clear_a_linked_question(self):
        self.store.open_question("current", "worker")
        self.store.settle_hold(7, self.store.begin_link(7, "current"), True)
        self.tracking.decisions.add(Decision("current", "question", "another", "Question", "Other?", 1, "fwd", "Yes"))
        self.assertEqual(self.attention()["decisions"], [{"id": "current", "text": None}])

    def test_an_orchestrator_wait_is_not_an_operator_decision(self):
        self.park("Waiting on: orchestrator")
        self.card["step"]["text"] = "Waiting on: orchestrator"
        self.assertEqual(self.attention()["state"], "orchestrator")

    def test_approval_is_independent_of_a_delivered_question(self):
        self.ask("first", link=True)
        self.store.question_delivered("first", "worker")
        self.block()
        self.card["step"]["text"] = "waiting: operator approval"
        self.assertEqual(self.attention()["state"], "operator")

    def test_an_open_worker_question_is_an_operator_decision_with_its_text(self):
        self.row["labels"] = []
        self.card.clear()
        self.card["id"] = "card"
        self.ask("first")
        self.assertEqual(self.attention(), {"state": "operator", "decisions": [{"id": "first", "text": "first?"}],
                                            "blockers": [], "delivery": None})
        self.tracking.decisions.answer_question("first", "Proceed")
        self.assertEqual((self.attention()["state"], self.attention()["decisions"]), ("answered", []))

    def test_a_recorded_orchestrator_wait_goes_to_the_operator(self):
        self.row["labels"] = []
        self.card["stage"]["name"] = "Waiting"
        self.card["step"]["text"] = "Waiting on: orchestrator (merge slot)"
        self.assertEqual(self.attention()["state"], "operator")

    def test_a_worker_stop_is_a_notice_and_asks_nothing(self):
        self.row["labels"] = []
        self.card.clear()
        self.card["id"] = "card"
        self.store.open_question("stop", "worker")
        self.tracking.decisions.add(Decision("stop", "stop", "dispatch:worker", "Stopped", "Worker stopped", 100))
        self.assertIsNone(self.tracking.read("issues", REPO, 7)["data"]["waiting"])
        self.assertEqual((self.attention()["state"], self.attention()["decisions"]), ("none", []))

    def test_mid_turn_delivery_records_the_answer_without_scheduling_a_wake(self):
        self.card["stage"]["name"] = "Waiting"
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane",
                                event={"kind": "tool-start", "id": "read", "timeout": 60})
        self.ask("first")
        self.store.question_delivered("first", "worker")
        self.assertEqual(self.attention(), {"state": "answered", "decisions": [], "blockers": [], "delivery": None})
        self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
        [lease] = self.store.list_leases()
        self.assertIsNone(lease.wake)
        self.assertIsNone(self.store.claim_answer_prompt(lease))
        self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.assertEqual(self.attention()["state"], "operator")

    def test_closed_link_still_identifies_the_escalation_when_the_step_is_repeated(self):
        with patch.object(self.store, "_clock", return_value=100):
            self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
            self.store.update_lease(7, "coder", dispatch="worker", terminal="pane", event={"kind": "stop"})
            self.ask("escalation", link=True)
            self.store.question_delivered("escalation", "worker")
            self.assertEqual(self.tracking.waiting(REPO)[7]["questions"], [])
            self.assertEqual(self.attention()["delivery"], "pending")
        with patch.object(self.store, "_clock", return_value=177):
            self.store.note_step(7, "coder", "worker", "pane", "Waiting on: operator")
        self.assertEqual(self.attention(), {"state": "answered", "decisions": [], "blockers": [], "delivery": None})

    def defer(self, label="held", *, hold=True):
        self.poller.cached_comments = lambda repository, number: []
        self.row["labels"] = [{"name": label}]
        self.card.update(status={"name": "Held"}, step={"text": "Waiting on: operator (deferred sign-off)"})
        self.store.delete_lease(7, "coder")
        if hold:
            self.store.settle_hold(7, self.store.begin_operator_hold(7), True)

    def test_a_parked_held_ticket_asks_nothing_until_the_hold_label_or_status_goes(self):
        quiet = {"state": "none", "decisions": [], "blockers": [], "delivery": None}
        hold = [{"id": "hold:2", "text": "Waiting on: operator (deferred sign-off)"}]
        for label in ("held", "later"):
            self.defer(label)
            self.assertEqual(self.attention(), quiet)
        self.card["stage"] = None
        self.assertEqual(self.attention(), quiet)
        self.row["labels"] = []
        self.assertEqual(self.attention()["decisions"], hold)
        self.row["labels"] = [{"name": "held"}]
        self.card["status"]["name"] = "Waiting"
        self.assertEqual(self.attention()["decisions"], hold)
        self.card["status"]["name"] = "Held"
        self.assertEqual(self.attention(), quiet)
        self.assertEqual(self.store.hold(7)["kind"], "operator")

    def test_a_parked_held_ticket_keeps_its_blockers_and_source_warnings(self):
        self.defer()
        self.block()
        self.assertEqual(self.attention(), {"state": "waiting", "decisions": [], "blockers": [REF], "delivery": None})
        self.sources["issues"].update(stale=True, restored=True)
        self.assertEqual(self.attention(), {"state": "stale", "decisions": [], "blockers": [], "delivery": None})

    def test_a_held_ticket_still_shows_a_linked_question(self):
        self.defer()
        self.store.open_lease(7, "coder", repository=REPO, stage="Coding", session=self.session)
        self.ask("first", link=True)
        self.assertEqual(self.attention()["decisions"], [{"id": "first", "text": "first?"}])

    def test_a_held_ticket_with_a_worker_round_approval_or_unsettled_hold_still_needs_the_operator(self):
        self.defer()
        self.card["step"]["text"] = "waiting: operator approval"
        self.assertIn("gate:waiting: operator approval", [item["id"] for item in self.attention()["decisions"]])
        self.card["step"]["text"] = "Waiting on: operator"
        self.assertEqual(self.attention()["decisions"], [])
        operation = self.store.begin_operator_hold(7)
        self.assertEqual(self.attention()["state"], "operator")
        self.store.settle_hold(7, operation, False)
        self.assertEqual(self.attention()["decisions"], [])
        self.store.open_lease(7, "coder", repository=REPO, stage="Coding", session=self.session)
        self.assertEqual(self.attention()["state"], "operator")
        self.park("Waiting on: operator")
        self.assertEqual(self.tracking.leases(REPO), [])
        self.assertEqual(self.attention()["state"], "operator")

    def test_a_held_ticket_without_a_recorded_operator_hold_keeps_its_wait(self):
        self.defer(hold=False)
        self.assertEqual(self.attention()["state"], "operator")
        self.card["stage"] = None
        self.assertEqual(self.attention()["state"], "operator")
