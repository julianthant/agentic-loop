import tempfile
from pathlib import Path
from unittest.mock import patch

from tests.cli.test_advise import AdviseCase
from tests.cli.test_review import SHA, CommandCase, lease_row
from tests.cli.test_verdict import REVIEWER, FakeGitHub, record_verdicts


def logged(tracking):
    return [(body["role"], body["action"], body["log"]["kind"], body["log"]["text"])
            for body in tracking.writes if "log" in body]


class ReviewerEventTest(CommandCase):
    def test_a_reviewer_start_and_its_replacement_each_log_reviewer_started_once(self):
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.tracking.lease("reviewer")["updated_at"] -= 16 * 60
        self.assertEqual(self.invoke("review", SHA)[0], 0)
        self.assertEqual(logged(self.tracking), [("reviewer", "open", "reviewer_started", SHA[:7]),
                                                 ("reviewer", "replace", "reviewer_started", SHA[:7])])

    def test_a_verdict_logs_verdict_posted_with_its_recorded_verdict(self):
        self.tracking.leases.append(lease_row("reviewer", REVIEWER, commit=SHA))
        record_verdicts(self.tracking)
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as findings:
            findings.write("1. Rename the helper.\n")
        self.addCleanup(Path(findings.name).unlink)
        with patch("fleet.cli.verdict.GitHub", FakeGitHub(self.tracking)):
            code, output = self.invoke("verdict", "FIX", "--body-file", findings.name,
                                       dispatch="ctx_reviewer", terminal="pane-reviewer")
        self.assertEqual(code, 0, output)
        self.assertEqual(logged(self.tracking), [("reviewer", "verdict", "verdict_posted", f"REVIEW VERDICT: FIX {SHA}")])


class AdvisorEventTest(AdviseCase):
    def test_an_advisor_start_logs_started_and_its_release_logs_ended(self):
        self.assertEqual(self.ask()[0], 0)
        self.assertEqual(self.advise("--done")[0], 0)
        self.assertEqual(logged(self.tracking), [("advisor", "open", "started", "Escalation 1"),
                                                 ("advisor", "delete", "ended", "")])
