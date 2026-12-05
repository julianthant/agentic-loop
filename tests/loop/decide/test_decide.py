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
                start,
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

    def test_third_restart_without_new_commit_moves_up_a_tier(self):
        dead = 15 * MINUTE
        cases = {
            "second restart stays": (
                ticket(head="abc"), lease(age=dead, restarts=1, commit="abc"),
                Action("restart", 1, "coder", 2, "normal"),
            ),
            "third restart, same commit": (
                ticket(head="abc"), lease(age=dead, restarts=2, commit="abc"),
                Action("restart", 1, "coder", 3, "hard"),
            ),
            "third restart, no commit yet": (
                ticket(), lease(age=dead, restarts=2), Action("restart", 1, "coder", 3, "hard"),
            ),
            "third restart, new commit": (
                ticket(head="def"), lease(age=dead, restarts=2, commit="abc"),
                Action("restart", 1, "coder", 3, "normal"),
            ),
            "hard moves to top": (
                ticket(), lease(age=dead, restarts=2, tier="hard"), Action("restart", 1, "coder", 3, "top"),
            ),
            "top is listed for a decision and still restarted": (
                ticket(), lease(age=dead, restarts=2, tier="top"),
                Action("restart", 1, "coder", 3, "top", needs_decision=True),
            ),
            "sixth restart moves again": (
                ticket(), lease(age=dead, restarts=5, tier="hard"), Action("restart", 1, "coder", 6, "top"),
            ),
        }
        for name, (row_ticket, row, expected) in cases.items():
            with self.subTest(name):
                self.assertActions([row_ticket], [row], [expected])

    def test_closed_ticket_lease_gets_no_action(self):
        self.assertActions([ticket(open=False)], [lease(age=20 * MINUTE)], [])
        self.assertActions([], [lease(age=20 * MINUTE)], [])

    def test_action_key(self):
        action = Action("restart", 4, "coder", 2, "normal")
        self.assertEqual(action.key, (4, "coder", 2))


if __name__ == "__main__":
    unittest.main()
