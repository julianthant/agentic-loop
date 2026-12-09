from dataclasses import replace

from fleet.loop.decide import Ticket
from fleet.loop.mail.settle import settle_by_hand
from fleet.loop.run.rounds import plan
from fleet.store import Decision, open_project
from fleet.store.tickets import TicketRound
from tests.loop.run.support import REPO, ROUTE, LoopCase, row
from tests.loop.run.test_idle_stops import IdleStopCase


class AutoSettleTest(IdleStopCase):
    def add(self, message_id, kind, lease, **fields):
        self.decisions.add(Decision(message_id, kind, lease.session.dispatch, "#1: Merge?", "Merge?",
                                    self.clock.now, **fields))

    def settled(self, message_id):
        return [line for line in self.logs if f"mail {message_id}: " in line
                and ("settled" in line or "superseded" in line)]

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

    def test_a_decision_whose_asker_has_no_live_lease_is_settled(self):
        lease = self.live(7)
        self.tracking.rows = [row(7)]
        self.add("gone-q", "question", lease, forward_id="fwd-7")
        with open_project(self.project.database) as store:
            store.delete_lease(7, "coder")
        self.poll()
        self.assertFalse(self.stored("gone-q"))
        self.assertEqual(len(self.settled("gone-q")), 1)

    def test_a_reply_to_a_gone_asker_settles_as_answered_undeliverable(self):
        lease = self.live(8)
        self.tracking.rows = [row(8)]
        self.add("answered-q", "question", lease, forward_id="fwd-8", answer="Merge it")
        with open_project(self.project.database) as store:
            store.delete_lease(8, "coder")
        self.poll()
        self.assertFalse(self.stored("answered-q"))
        self.assertEqual(len(self.settled("answered-q")), 1)

    def test_a_held_stop_for_a_worker_waiting_on_purpose_is_settled_but_a_busy_one_is_not(self):
        waiting = self.live(2, blocked="Waiting on: issue:4")
        busy = self.live(4, blocked="Editing the mail filter")
        for name, lease in (("stop-round", waiting), ("stop-busy", busy)):
            self.add(name, "stop", lease)
            self.assertTrue(self.decisions.hold_notice(name))
        self.poll()
        self.assertFalse(self.stored("stop-round"))
        self.assertTrue(self.stored("stop-busy"))
        self.assertIn("waits on purpose", self.settled("stop-round")[0])

    def test_the_orchestrator_settles_one_decision_by_hand(self):
        lease = self.live(9)
        self.add("hand-q", "question", lease)
        lines = []
        self.assertTrue(settle_by_hand(self.decisions, "hand-q", "operator handled it", lines.append))
        self.assertFalse(self.stored("hand-q"))
        self.assertIn("settled by hand: operator handled it", lines[0])
        self.assertFalse(settle_by_hand(self.decisions, "hand-q", "again", lines.append))


class StaleWaitTest(LoopCase):
    def test_a_leased_round_waiting_on_a_closed_issue_is_flagged_stale(self):
        self.open_lease(age=0)
        [lease] = self.leases()
        exited = replace(lease, harness={"confirmed_exit": True})
        ticket = Ticket(1, True, "In Progress", "M1", type="Task")
        state = TicketRound(REPO, 1, "coding", "1" * 40, "task/a", "/worktree", 1, "normal", 1000,
                            "mac", "dispatch", "terminal", "Waiting on: issue:2", None, coder_route=ROUTE)
        for evidence, expected in (({(REPO, 2): "closed"}, [f"the round waits on {REPO}#2, which has closed"]),
                                   ({(REPO, 2): "open"}, [])):
            with self.subTest(evidence=evidence):
                _, actions, flags = plan({1: ticket}, {1: state}, [exited], now=1961, evidence=evidence)
                self.assertEqual(actions, [])
                self.assertEqual([flag["reason"] for flag in flags], expected)
