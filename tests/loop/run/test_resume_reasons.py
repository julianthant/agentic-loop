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
    def assert_resumes(self, reason, number):
        blocker = row(number, status="In Progress")
        self.tracking.rows.append(blocker)
        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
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

    def test_repository_reference_without_a_prefix_resumes(self):
        blocker = row(3, status="In Progress")
        reason = "Waiting on: other/project#3, then rebuild 2 clones."
        fresh_issue = self.tracking.fresh_issue

        def lookup(repo, number):
            return blocker if (repo, number) == ("other/project", 3) else fresh_issue(repo, number)

        self.assertEqual(self.invoke("--blocked", reason)[0], 0)
        blocker["state"] = "closed"
        with patch.object(self.tracking, "fresh_issue", side_effect=lookup):
            for _ in range(4):
                self.check()
        self.assertEqual((len(self.starts()), self.ticket().blocked), (1, None))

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
