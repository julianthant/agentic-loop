import unittest

from fleet.loop.decide import decide
from fleet.loop.run.inputs import read_ticket
from tests.loop.run.support import row

HEAD = "Tier: normal\nKind: backend\nBranch: `task/a`\n"
LOCAL = "https://api.github.com/repos/team/project"


def link(number, repo=None, state="CLOSED"):
    return {"number": number, "state": state} | ({"repository": {"nameWithOwner": repo}} if repo else {})


def starts(*rows):
    return [action.issue for action in decide([read_ticket(item)[0] for item in rows], [], 0)]


class BlockerReadinessTest(unittest.TestCase):
    def test_a_named_blocker_missing_from_the_polled_links_holds_the_start(self):
        body = HEAD + "Blocked by: #3, `other/plans#4`"
        stale = row(1, body=body) | {"blocked_by": [link(3)]}
        linked = row(2, body=body) | {"blocked_by": [link(3), link(4, "other/plans")]}
        elsewhere = row(3, body=body) | {"blocked_by": [link(3), link(4, "team/project")]}
        self.assertEqual([read_ticket(item)[0].open_blockers for item in (stale, linked, elsewhere)], [(4,), (), (4,)])
        self.assertEqual(starts(stale, linked, elsewhere), [2])

    def test_a_bare_reference_resolves_to_the_ticket_repository(self):
        body = HEAD + "Blocked by: #4, other/plans#4"
        collision = row(1, body=body) | {"repository_url": LOCAL, "blocked_by": [link(4, "other/plans")]}
        both = row(2, body=body) | {"repository_url": LOCAL,
                                     "blocked_by": [link(4, "other/plans"), link(4, "team/project")]}
        self.assertEqual(read_ticket(collision)[0].open_blockers, (4,))
        self.assertEqual(starts(collision, both), [2])

    def test_an_indented_blocker_line_holds_the_start(self):
        indented = row(1, body=HEAD + "  Blocked by: #3")
        self.assertEqual(read_ticket(indented)[0].open_blockers, (3,))
        self.assertEqual(starts(indented), [])

    def test_a_malformed_reference_does_not_stop_the_project_read(self):
        malformed = row(1, body=HEAD + "Blocked by: #" + "9" * 5000)
        self.assertEqual(starts(malformed, row(2)), [1, 2])

    def test_a_ticket_blocked_by_none_starts(self):
        self.assertEqual(starts(row(1, body=HEAD + "Blocked by: none"), row(2)), [1, 2])

    def test_only_a_todo_card_waits_on_an_unlinked_blocker(self):
        coding = row(1, status="In Progress", body=HEAD + "Blocked by: #3")
        self.assertEqual(read_ticket(coding)[0].open_blockers, ())


if __name__ == "__main__":
    unittest.main()
