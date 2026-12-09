from dataclasses import replace
from unittest.mock import patch

from fleet.loop.decide import Ticket
from fleet.loop.mail.settle import GONE, UNDELIVERABLE, settle_by_hand
from fleet.loop.run import questions
from fleet.loop.run.rounds import plan
from fleet.store import Decision, open_project
from fleet.store.tickets import TicketRound
from tests.loop.run.support import REPO, ROUTE, LoopCase, row
from tests.loop.run.test_idle_stops import IdleStopCase, notice


class AutoSettleTest(IdleStopCase):
    def add(self, message_id, kind, lease, **fields):
        self.decisions.add(Decision(message_id, kind, lease.session.dispatch, "#1: Merge?", "Merge?",
                                    self.clock.now, **fields))

    def settled(self, message_id):
        return [line for line in self.logs if f"mail {message_id}: " in line]

    def test_a_decision_for_a_closed_ticket_is_settled_with_its_reason(self):
        lease = self.live(5)
        self.tracking.rows = [row(5) | {"state": "closed"}]
        self.add("closed-q", "question", lease)
        self.poll()
        self.assertFalse(self.stored("closed-q"))
        self.assertEqual(len(self.settled("closed-q")), 1)
        self.assertIn("ticket #5 is closed", self.settled("closed-q")[0])

    def test_an_open_ticket_with_a_live_asker_keeps_its_decision(self):
        lease = self.live(6)
        self.tracking.rows = [row(6)]
        self.add("open-q", "question", lease)
        self.poll()
        self.assertTrue(self.stored("open-q"))
        self.assertEqual(self.settled("open-q"), [])

    def gone(self, issue, message_id, kind, **fields):
        lease = self.live(issue)
        self.tracking.rows = [row(issue)]
        self.add(message_id, kind, lease, **fields)
        with open_project(self.project.database) as store:
            store.delete_lease(issue, "coder")

    def test_a_forwarded_notice_from_a_gone_asker_is_settled_with_the_gone_reason(self):
        for issue, kind in ((7, "stop"), (10, "failed report")):
            with self.subTest(kind=kind):
                self.gone(issue, f"gone-{issue}", kind, forward_id=f"fwd-{issue}")
                self.poll()
                self.assertFalse(self.stored(f"gone-{issue}"))
                self.assertIn(f"settled: {GONE}", self.settled(f"gone-{issue}")[0])

    def replaced(self, issue, message_id, kind, **fields):
        lease = self.live(issue)
        self.tracking.rows = [row(issue)]
        self.add(message_id, kind, lease, **fields)
        with open_project(self.project.database) as store, store._transaction():
            store._connection.execute(
                "UPDATE leases SET dispatch = ?, terminal = ? WHERE issue = ? AND role = 'coder'",
                (f"new-{issue}", f"new-term-{issue}", issue))

    def test_stop_rows_of_a_retired_dispatch_are_cleared_while_a_replacement_holds_the_seat(self):
        for issue, kind, forward in ((13, "idle stop", None), (14, "stop rate", "old-14")):
            with self.subTest(kind=kind):
                self.replaced(issue, f"old-{issue}", kind, forward_id=forward, answer="held")
                self.poll()
                self.assertFalse(self.stored(f"old-{issue}"))
                self.assertIn(f"settled: {GONE}", self.settled(f"old-{issue}")[0])
        self.assertFalse(self.decisions.has_mail())

    def test_a_forwarded_unanswered_stop_of_a_replaced_dispatch_waits_for_its_answer(self):
        self.replaced(16, "old-16", "stop", forward_id="fwd-16")
        self.poll()
        self.assertTrue(self.stored("old-16"))

    def test_an_answered_stop_of_a_replaced_dispatch_whose_relay_failed_is_relayed_on_the_retry(self):
        self.replaced(18, "old-18", "stop", forward_id="fwd-18", answer="continue")
        with patch.object(questions, "answer_leases", return_value=False):
            self.poll()
        self.assertTrue(self.stored("old-18"))
        self.assertFalse([line for line in self.settled("old-18") if "settled:" in line])
        self.poll()
        self.assertFalse(self.stored("old-18"))
        self.assertEqual(len([name for name, _ in self.orca.calls if name == "reply"]), 2)

    def test_stop_rows_of_the_current_dispatch_are_kept(self):
        lease = self.live(17)
        self.tracking.rows = [row(17)]
        self.add("cur-17", "stop rate", lease, forward_id="cur-17", answer="held")
        self.poll()
        self.assertTrue(self.stored("cur-17"))

    def test_a_reply_to_a_gone_asker_settles_as_answered_undeliverable(self):
        self.gone(8, "answered-8", "failed report", forward_id="fwd-8", answer="Merge it")
        self.poll()
        self.assertFalse(self.stored("answered-8"))
        self.assertIn(f"settled: {UNDELIVERABLE}", self.settled("answered-8")[0])

    def test_a_held_marker_is_not_an_answer(self):
        self.gone(11, "held-11", "stop")
        self.assertTrue(self.decisions.hold_notice("held-11"))
        self.poll()
        self.assertFalse(self.stored("held-11"))
        self.assertIn(f"settled: {GONE}", self.settled("held-11")[0])

    def test_a_question_from_a_gone_asker_is_cleared(self):
        self.gone(12, "gone-q", "question", forward_id="fwd-12")
        self.poll()
        self.assertFalse(self.stored("gone-q"))

    def test_a_held_stop_for_a_worker_waiting_on_purpose_is_settled_but_a_busy_one_is_not(self):
        waiting = self.live(2, blocked="Waiting on: issue:4")
        busy = self.live(4, blocked="Editing the mail filter")
        for name, lease in (("stop-round", waiting), ("stop-busy", busy)):
            self.add(name, "stop", lease)
            self.assertTrue(self.decisions.hold_notice(name))
        self.poll()
        self.assertFalse(self.stored("stop-round"))
        self.assertTrue(self.stored("stop-busy"))
        self.assertIn("settled: the worker waits on purpose (Waiting on: issue:4)", self.settled("stop-round")[0])
        self.assertEqual(self.settled("stop-busy"), [])

    def test_the_orchestrator_settles_one_decision_by_hand(self):
        lease = self.live(9)
        self.add("hand-q", "question", lease)
        lines = []
        self.assertTrue(settle_by_hand(self.decisions, "hand-q", "operator handled it", lines.append))
        self.assertFalse(self.stored("hand-q"))
        self.assertIn("settled by hand: operator handled it", lines[0])
        self.assertFalse(settle_by_hand(self.decisions, "hand-q", "again", lines.append))

    def hand_back(self, issue):
        lease = self.live(issue)
        with open_project(self.project.database) as store:
            store.complete_round(REPO, issue, dispatch=lease.session.dispatch, terminal=lease.session.terminal,
                                 branch=f"task/{issue}", worktree=f"/checkout/{issue}", pushed="a" * 40)
            state, parked = store.ticket_round(REPO, issue), store.parked_coder(issue)
            coder = any(row.issue == issue and row.role == "coder" for row in store.list_leases())
        self.assertNotEqual(state.state, "coding")
        self.assertEqual(state.dispatch, lease.session.dispatch)
        self.assertFalse(coder)
        self.assertIsNotNone(parked)
        self.assertFalse(parked.closed)
        self.assertEqual((parked.session.dispatch, parked.session.terminal),
                         (lease.session.dispatch, lease.session.terminal))
        return lease

    def test_a_stop_for_a_handed_back_round_is_settled_and_not_forwarded(self):
        for reason in (None, "finished"):
            with self.subTest(stopReason=reason):
                issue = 30 if reason is None else 31
                lease = self.hand_back(issue)
                message = notice(f"handed-{issue}", lease)
                if reason is not None:
                    message["payload"] = {**message["payload"], "stopReason": reason}
                before = len(self.sends())
                self.poll(message)
                self.assertEqual(len(self.sends()), before)
                self.assertFalse(self.stored(f"handed-{issue}"))
                settled = self.settled(f"handed-{issue}")
                self.assertEqual(len(settled), 1)
                self.assertIn("settled: the round was already handed back", settled[0])
                self.assertNotIn(GONE, settled[0])
                self.assertNotIn(UNDELIVERABLE, settled[0])
        before = len(self.sends())
        self.poll(notice("other-dispatch", sender="ctx_other"))
        self.assertEqual(len(self.sends()), before + 1)
        self.assertTrue(self.stored("other-dispatch"))
        self.assertEqual(self.settled("other-dispatch"), [])

    def test_a_stop_for_a_coding_round_is_forwarded_once(self):
        lease = self.live(32, blocked="Editing the mail filter")
        with open_project(self.project.database) as store:
            self.assertEqual(store.ticket_round(REPO, 32).state, "coding")
            self.assertTrue(any(row.issue == 32 and row.role == "coder" for row in store.list_leases()))
        before = len(self.sends())
        self.poll(notice("coding-stop", lease))
        self.assertEqual(len(self.sends()), before + 1)
        self.assertEqual(self.sends()[-1]["body"], "Worker stopped without reporting")
        self.assertTrue(self.stored("coding-stop"))
        self.assertIsNotNone(self.decision("coding-stop").forward_id)
        self.assertFalse(any("handed back" in line for line in self.logs))


class StaleWaitTest(LoopCase):
    def test_a_leased_round_waiting_on_a_closed_issue_is_flagged_stale(self):
        self.open_lease(age=0)
        [lease] = self.leases()
        ticket = Ticket(1, True, "In Progress", "M1", type="Task")
        state = TicketRound(REPO, 1, "coding", "1" * 40, "task/a", "/worktree", 1, "normal", 1000,
                            "mac", "dispatch", "terminal", "Waiting on: issue:2", None, coder_route=ROUTE)
        live, exited = lease, replace(lease, harness={"confirmed_exit": True})
        reason = f"the round waits on {REPO}#2, which has closed"
        for leases, evidence, expected in (([live], {(REPO, 2): "closed"}, [reason]),
                                           ([exited], {(REPO, 2): "closed"}, [reason]),
                                           ([live], {(REPO, 2): "open"}, [])):
            with self.subTest(exited=leases[0] is exited, evidence=evidence):
                _, actions, flags = plan({1: ticket}, {1: state}, leases, now=1961, evidence=evidence)
                self.assertEqual(actions, [])
                self.assertEqual([flag["reason"] for flag in flags], expected)
