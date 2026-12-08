from unittest.mock import patch

from fleet.loop.run.inputs import TrackingError

from .support import row
from .test_rounds import RoundCase

RECORDED = (
    "Waiting on: issue:2593. Coordinator ruled that both benchmark arms wait for the forward migration. "
    "Candidate f9f36d3a5bc21dd9675e6fc97ad0c758958ae865 is pushed and green; handoff.md records the next "
    "timing and proof steps.",
    "Waiting on: issue:2593. Code pushed at 77209b0849 (CI on 1d322a3334 green); before/after timing needs "
    "a clone that opens, which #2593 fixes. Restart after it merges.",
    "Waiting on: issue:2593 - Development copy holds an earlier schema 59; before/after G4 copy proof runs "
    "after #2593 merges. Code complete, CI green on 038caf990f65ceafeb0ad78731c30e8c7d1e29d3.",
)


class RecordedReasonsTest(RoundCase):
    def assert_resumes(self, reason, *numbers):
        blockers = [row(number, status="In Progress") for number in numbers]
        self.tracking.rows.extend(blockers)
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        for blocker in blockers:
            for _ in range(3):
                self.check()
            self.assertEqual((self.starts(), self.ticket().blocked), ([], reason))
            blocker["state"] = "closed"
        for _ in range(4):
            self.check()
        self.assertEqual((len(self.starts()), self.ticket().blocked), (1, None))

    def test_benchmark_arms_reason_resumes(self):
        self.assert_resumes(RECORDED[0], 2593)

    def test_pushed_code_reason_resumes(self):
        self.assert_resumes(RECORDED[1], 2593)

    def test_earlier_schema_reason_resumes(self):
        self.assert_resumes(RECORDED[2], 2593)

    def test_bare_comma_list_resumes_after_both_close(self):
        self.assert_resumes("Waiting on: issue:2, 3", 2, 3)

    def test_bare_and_list_with_prose_resumes_after_both_close(self):
        self.assert_resumes("Waiting on: issue:2 and 3 must close", 2, 3)

    def test_bare_space_list_with_prose_resumes_after_both_close(self):
        self.assert_resumes("Waiting on: issue:2 3 both need to merge", 2, 3)

    def test_mixed_list_with_prose_resumes_after_all_close(self):
        self.assert_resumes("Waiting on: issue:2, 3 and 4 to merge", 2, 3, 4)

    def test_repository_reference_without_a_prefix_resumes(self):
        self.assert_repository_reference_resumes("other/project#3, then rebuild 2 clones.")

    def test_backticked_repository_reference_without_a_prefix_resumes(self):
        self.assert_repository_reference_resumes("`other/project#3`")

    def assert_repository_reference_resumes(self, detail):
        blocker = row(3, status="In Progress")
        reason = f"Waiting on: {detail}"
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            return blocker if (repo, number) == ("other/project", 3) else fresh_issue(repo, number)

        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        blocker["state"] = "closed"
        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            for _ in range(4):
                self.check()
        self.assertEqual((len(self.starts()), self.ticket().blocked), (1, None))

    def test_ambiguous_additional_wait_keeps_the_round_parked(self):
        self.tracking.rows.extend([row(2, status="In Progress") | {"state": "closed"},
                                   row(3, status="In Progress"), row(4, status="In Progress")])
        for detail in ("issue:2. Ticket:3 must close too.",
                       "issue:2 - ticket:3 must close too",
                       "issue:2; also wait for #3 to close",
                       "issue:2, also wait for #3 to close",
                       "issue:2. Also wait for other/project#2 to close.",
                       "issue:2, 3 to merge",
                       "issue:2, 3 must also close",
                       "issue:2, 3 (both)",
                       "issue:2, 3: the follow-up",
                       "issue:2, and 3 to merge",
                       "issue:2, 3, 4 to merge",
                       "issue:2 and 3, 4 to merge",
                       "issue:2; 3",
                       "issue:2 - 3",
                       "issue:2. 3 too",
                       "issue:2, also 3",
                       "issue:2 to merge, 3 too",
                       "issue:2, 59 is the schema on the development copy."):
            reason = f"Waiting on: {detail}"
            with self.subTest(reason=reason):
                self.assertEqual(self.invoke("--blocked", reason)[0], 0)
                for _ in range(4):
                    result = self.check()
                self.assertEqual((self.starts(), self.ticket().blocked), ([], reason))
                self.assertEqual([flag["reason"] for flag in result["decisions"]], [reason])
                self.open_lease(age=0)

    def test_operator_wait_or_unread_reference_after_a_clause_end_stays_parked(self):
        self.tracking.rows.append(row(2, status="In Progress") | {"state": "closed"})
        for reason in ("Waiting on: operator (Development recopy, Duo)",
                       "Waiting on: issue:2. Then the operator approves the recopy.",
                       "Waiting on: issue:2 - orchestrator ruling",
                       "Waiting on: issue:2; operator Duo",
                       "Waiting on: issue:2, ticket:unknown",
                       "Waiting on: issue:2; issue:3"):
            with self.subTest(reason=reason):
                self.assertEqual(self.invoke("--blocked", reason)[0], 0)
                with patch.object(self.tracking, "fresh_issue", side_effect=TrackingError("unexpected lookup")):
                    result = self.check()
                self.assertEqual([flag["reason"] for flag in result["decisions"]], [reason])
                self.assertEqual(self.starts(), [])
                self.open_lease(age=0)
