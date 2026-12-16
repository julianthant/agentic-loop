from unittest.mock import patch

from fleet.store import StoreError, coder_sessions, open_project
from fleet.store.outcomes import closed_outcomes

from .support import REPO, row
from .test_closed import ClosedTicketCase


class ClosedOutcomeTest(ClosedTicketCase):
    def outcomes(self):
        with open_project(self.project.database) as store:
            return closed_outcomes(store, REPO, 0)

    def test_a_ticket_closed_by_its_merged_pull_request_leaves_one_outcome_with_its_skills_line(self):
        ticket = self.close_ticket(merged=True)
        ticket["body"] += "\nSkills: none"
        self.check()
        self.check()

        [found] = self.outcomes()
        self.assertEqual((found["issue"], found["kind"], found["skills"], found["merged"], found["sessions"]),
                         (1, "backend", "none", True, 1))

    def test_a_ticket_closed_without_a_merge_leaves_an_unmerged_outcome(self):
        self.close_ticket()
        self.check()
        self.check()

        [found] = self.outcomes()
        self.assertEqual((found["issue"], found["skills"], found["merged"]), (1, None, False))

    def test_a_closure_found_only_by_its_own_lookup_is_recorded(self):
        closed = self.close_ticket()
        self.tracking.rows = []
        self.tracking.issue = self.tracking.fresh_issue = lambda repo, number: closed
        self.check()
        self.check()

        self.assertEqual([found["issue"] for found in self.outcomes()], [1])

    def test_an_open_ticket_has_no_outcome(self):
        self.tracking.rows = [row(status="In Progress")]
        self.open_lease(age=60)
        self.check()

        self.assertEqual(self.outcomes(), [])

    def test_a_failed_outcome_write_is_logged_and_does_not_stop_cleanup_and_a_later_check_records_it(self):
        self.close_ticket()
        with patch("fleet.loop.run.outcomes.record_closes", side_effect=StoreError("database is locked")):
            self.check()

        with open_project(self.project.database) as store:
            self.assertEqual(coder_sessions(store, 1), [])
        self.assertTrue(any("outcomes not recorded" in line for line in self.logs))
        self.assertEqual(self.outcomes(), [])
        self.check()
        self.assertEqual([found["issue"] for found in self.outcomes()], [1])
