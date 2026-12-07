import unittest

from fleet.loop.decide import Action, Ticket, decide
from fleet.store import Lease, LeaseSession

NOW = 100_000
MINUTE = 60
SESSION = LeaseSession("dispatch-one", "pane-one", "host-one", "seat-one", "route-one", "normal")


def ticket(issue=1, **fields):
    return Ticket(**{"issue": issue, "open": True, "card": "Todo", "milestone": "M1", "type": "Task", **fields})


def lease(issue=1, role="coder", age=0, prompted=False, restarts=0, commit=None, tier="normal"):
    updated = NOW - age
    return Lease(
        issue=issue, role=role, repository="example/project", stage="coding", commit=commit,
        session=LeaseSession(
            SESSION.dispatch, SESSION.terminal, SESSION.host, SESSION.account, SESSION.route, tier
        ),
        restarts=restarts, started_at=updated, updated_at=updated,
        prompted_at=updated + 1 if prompted else None, age_seconds=age,
    )


class DecideTest(unittest.TestCase):
    def assertActions(self, tickets, leases, expected):
        self.assertEqual(decide(tickets, leases, NOW), expected)

    def test_readiness(self):
        start = [Action("start", 1, "coder", 0, "normal")]
        cases = {
            "ready": ([ticket()], [], start),
            "tier comes from the ticket": (
                [ticket(tier="hard")], [], [Action("start", 1, "coder", 0, "hard")],
            ),
            "closed": ([ticket(open=False)], [], []),
            "a Bug is a ticket": ([ticket(type="Bug")], [], start),
            "a Feature parent": ([ticket(type="Feature")], [], []),
            "an untyped issue": ([ticket(type=None)], [], []),
            "not in Todo": ([ticket(card="In progress")], [], []),
            "no card": ([ticket(card=None)], [], []),
            "no milestone": ([ticket(milestone=None)], [], []),
            "open blocker": ([ticket(open_blockers=(7,))], [], []),
            "labelled later": ([ticket(labels=frozenset({"bug", "later"}))], [], []),
            "card says Needs you": ([ticket(agent_state="Needs you")], [], []),
            "other labels and states do not hold": (
                [ticket(labels=frozenset({"bug"}), agent_state="Coding")], [], start,
            ),
            "live coder lease": ([ticket()], [lease(age=5 * MINUTE)], []),
            "live reviewer lease": ([ticket()], [lease(role="reviewer")], []),
            "dead reviewer lease is not live": ([ticket()], [lease(role="reviewer", age=15 * MINUTE)], start),
            "shared over-ceiling file with a live ticket": (
                [ticket(ceiling_files={"a.py"}), ticket(2, card="Coding", ceiling_files={"a.py", "b.py"})],
                [lease(2)],
                [],
            ),
            "shared file with a ticket whose lease died": (
                [ticket(ceiling_files={"a.py"}), ticket(2, card="Coding", ceiling_files={"a.py"})],
                [lease(2, role="reviewer", age=15 * MINUTE)],
                start,
            ),
            "different over-ceiling files": (
                [ticket(ceiling_files={"a.py"}), ticket(2, card="Coding", ceiling_files={"b.py"})],
                [lease(2)],
                start,
            ),
            "two ready tickets sharing a file start one at a time": (
                [ticket(ceiling_files={"a.py"}), ticket(2, ceiling_files={"a.py"})], [], start,
            ),
            "closed ticket's leftover claim blocks nothing": (
                [ticket(ceiling_files={"a.py"}), ticket(2, open=False, card="Done", ceiling_files={"a.py"})],
                [lease(2), lease(2, role="reviewer")],
                [Action("release", 2, "reviewer", 0, "normal"), Action("release", 2, "coder", 0, "normal"), *start],
            ),
        }
        for name, (tickets, leases, expected) in cases.items():
            with self.subTest(name):
                self.assertActions(tickets, leases, expected)

    def test_lease_ages(self):
        coding = [ticket(card="Coding")]
        cases = {
            "fresh": (lease(age=9 * MINUTE + 59), []),
            "prompt at 10 minutes": (lease(age=10 * MINUTE), [Action("prompt", 1, "coder", 0, "normal")]),
            "prompt carries the attempt": (
                lease(age=10 * MINUTE, restarts=2), [Action("prompt", 1, "coder", 2, "normal")],
            ),
            "prompted once only": (lease(age=12 * MINUTE, prompted=True), []),
            "still prompted at 14:59": (
                lease(age=15 * MINUTE - 1), [Action("prompt", 1, "coder", 0, "normal")],
            ),
            "restart at 15 minutes": (lease(age=15 * MINUTE), [Action("restart", 1, "coder", 1, "normal")]),
            "restart after a prompt": (
                lease(age=40 * MINUTE, prompted=True), [Action("restart", 1, "coder", 1, "normal")],
            ),
            "reviewer at 10 minutes": (lease(role="reviewer", age=10 * MINUTE), []),
            "dead reviewer": (lease(role="reviewer", age=15 * MINUTE), []),
        }
        for name, (row, expected) in cases.items():
            with self.subTest(name):
                self.assertActions(coding, [row], expected)

    def test_a_session_waiting_on_its_question_keeps_its_lease(self):
        coding = [ticket(card="Coding")]
        waiting = {SESSION.dispatch}
        for age in (10 * MINUTE, 15 * MINUTE, 3 * 60 * MINUTE):
            with self.subTest(age=age):
                self.assertEqual(decide(coding, [lease(age=age)], NOW, waiting), [])
        by_terminal = decide(coding, [lease(age=20 * MINUTE)], NOW, {SESSION.terminal})
        self.assertEqual(by_terminal, [])
        other = decide(coding, [lease(age=20 * MINUTE)], NOW, {"dispatch-two"})
        self.assertEqual(other, [Action("restart", 1, "coder", 1, "normal")])

    def test_an_answer_for_an_ended_session_restarts_it_at_once(self):
        fresh = [lease(age=MINUTE)]
        restart = [Action("restart", 1, "coder", 1, "normal")]
        self.assertEqual(decide([ticket(card="Coding")], fresh, NOW, {SESSION.dispatch}, {1}), restart)
        self.assertEqual(decide([ticket(card="Coding")], fresh, NOW, frozenset(), {2}), [])
        held = decide([ticket(card="Coding", agent_state="Needs you")], fresh, NOW, frozenset(), {1})
        self.assertEqual(held, [Action("release", 1, "coder", 0, "normal")])

    def test_a_question_linked_hold_keeps_its_asker_while_other_holds_release_it(self):
        fresh, waiting = [lease(age=MINUTE)], {SESSION.dispatch}
        needs_you = ticket(card="Coding", agent_state="Needs you")
        release = [Action("release", 1, "coder", 0, "normal")]
        self.assertEqual(decide([needs_you], fresh, NOW, waiting, linked={1}), [])
        self.assertEqual(decide([needs_you], fresh, NOW, frozenset(), {1}, linked={1}),
                         [Action("restart", 1, "coder", 1, "normal")])
        self.assertEqual(decide([needs_you], fresh, NOW, waiting), release)
        self.assertEqual(decide([needs_you], fresh, NOW, waiting, linked={2}), release)
        labelled = ticket(card="Coding", agent_state="Needs you", labels=frozenset({"later"}))
        self.assertEqual(decide([labelled], fresh, NOW, waiting, linked={1}), release)
        self.assertEqual(decide([ticket(agent_state="Needs you")], [], NOW, linked={1}), [])
        advisor = lease(role="advisor", age=MINUTE)
        self.assertEqual(decide([needs_you], [advisor, *fresh], NOW, waiting, linked={1}), [])

    def test_restarts_never_change_the_tier(self):
        dead = 15 * MINUTE
        cases = (("normal", 0, None, None), ("normal", 2, None, None), ("normal", 2, "abc", "abc"),
                 ("normal", 2, "def", "abc"), ("hard", 2, None, None), ("hard", 5, None, None),
                 ("top", 2, None, None))
        for tier, restarts, head, commit in cases:
            with self.subTest(tier=tier, restarts=restarts, head=head, commit=commit):
                row = lease(age=dead, restarts=restarts, commit=commit, tier=tier)
                self.assertActions([ticket(head=head)], [row], [Action("restart", 1, "coder", restarts + 1, tier)])

    def test_closed_ticket_releases_all_leases_before_its_coder(self):
        roles = ("advisor", "reviewer", "coder")
        self.assertActions(
            [ticket(open=False)], [lease(role=role, age=20 * MINUTE) for role in reversed(roles)],
            [Action("release", 1, role, 0, "normal") for role in roles],
        )
        self.assertActions([], [lease(age=20 * MINUTE)], [])

    def test_action_key(self):
        action = Action("restart", 4, "coder", 2, "normal")
        self.assertEqual(action.key, (4, "coder", 2))


if __name__ == "__main__":
    unittest.main()
