from types import SimpleNamespace
from unittest import TestCase

from fleet.loop.run._dependency_wait import dependency_refs, stale_wait
from fleet.tracking.api.state import wait_fields


REPO = "team/project"
WAITS = (
    (2875, 2744, "Waiting on: ticket:2744. It owns … The #2875 brief requires its merge first"),
    (3160, 2744, "Waiting on: ticket:2744 — … Proof https://github.com/team/project/issues/3160#issuecomment-123"),
    (2813, 2713, "Waiting on: issue:2713 — stall 1 builds on #2713 …"),
)


class DependencyWaitTest(TestCase):
    def test_parked_round_tracks_only_its_blocker_and_flags_closure(self):
        ticket = SimpleNamespace(blocker_refs=())
        for issue, number, reason in WAITS:
            with self.subTest(issue=issue):
                state = SimpleNamespace(repository=REPO, issue=issue, state="coding", blocked=reason,
                                        tier="normal", updated_at=123)
                ref = (REPO, number)
                self.assertEqual(dependency_refs(reason, REPO, issue), {ref})
                self.assertEqual(wait_fields(state)["waits_on"], [{"repository": REPO, "number": number}])
                self.assertEqual(stale_wait(state, {ref: "open"}, ticket, leased=True), [])
                [flag] = stale_wait(state, {ref: "closed"}, ticket, leased=True)
                self.assertEqual((flag["issue"], flag["condition"]), (issue, "stale-wait"))

    def test_inline_citations_are_not_extra_blockers(self):
        for lead in ("issue:2", "ticket:2", "#2", "https://github.com/team/project/issues/2"):
            with self.subTest(lead=lead):
                reason = f"Waiting on: {lead} for #1 per https://github.com/Team/Project/issues/2#issuecomment-42"
                self.assertEqual(dependency_refs(reason, REPO, 1), {(REPO, 2)})
        reason = "Waiting on: #2 and other/project#3 — #1 needs #2 and Other/Project#3"
        self.assertEqual(dependency_refs(reason, REPO, 1), {(REPO, 2), ("other/project", 3)})

    def test_unlisted_or_unread_blocker_still_refuses_the_wait(self):
        for detail in (". #1 also needs #3", " — stall 1 needs ticket:3", " — other/project#1 must merge",
                       " — https://github.com/other/project/issues/2#issuecomment-42", " then 3",
                       " and issue:unknown", " and https://example.org/work/item", " — 3 too", " then operator"):
            with self.subTest(detail=detail):
                self.assertEqual(dependency_refs("Waiting on: issue:2" + detail, REPO, 1), frozenset())
