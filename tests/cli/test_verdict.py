import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.cli.test_review import SHA, CommandCase, FakeOrca, comment, lease_row

REVIEWER = {"dispatch": "ctx_reviewer", "terminal": "pane-reviewer", "host": "mac", "account": "cl1",
            "route": "claude/claude-sonnet-5-5/medium", "tier": "normal"}


class FakeGitHub:
    def __init__(self, tracking):
        self.tracking, self.posted = tracking, []

    def __call__(self):
        return self

    def comment(self, repo, number, body):
        self.posted.append((repo, number, body))
        self.tracking.comments.append(comment(body) | {"html_url": "https://github.test/c/1"})
        return "https://github.test/c/1"


class VerdictCommandTest(CommandCase):
    def setUp(self):
        super().setUp()
        self.tracking.leases.append(lease_row("reviewer", REVIEWER, commit=SHA))
        self.github = FakeGitHub(self.tracking)
        findings = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        findings.write("1. Rename the helper.\n")
        findings.close()
        self.addCleanup(Path(findings.name).unlink)
        self.findings = findings.name

    def deliver(self, kind="FIX", **session):
        session = {"dispatch": "ctx_reviewer", "terminal": "pane-reviewer"} | session
        with patch("fleet.cli.verdict.GitHub", self.github):
            return self.invoke("verdict", kind, "--body-file", self.findings, **session)

    def test_posts_the_result_reports_once_and_deletes_the_row(self):
        self.assertEqual(self.deliver(), (0, "https://github.test/c/1\n"))
        self.assertEqual(self.github.posted, [
            ("team/project", 14, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Rename the helper."),
        ])
        self.assertEqual(self.orca.sent, [("pane-coder", f"REVIEW VERDICT: FIX {SHA} for #14: https://github.test/c/1")])
        self.assertIsNone(self.tracking.lease("reviewer"))
        code, output = self.deliver()
        self.assertEqual(code, 0)
        self.assertIn("already delivered", output)
        self.assertEqual((len(self.github.posted), len(self.orca.sent)), (1, 1))

    def advisor(self):
        self.tracking.leases.append(lease_row("advisor", REVIEWER | {"tier": "top"}, commit=SHA) | {"stage": "Advising"})

    def ask(self, *reasons):
        self.tracking.comments += [comment(f"Escalation {i}: {reason}") for i, reason in enumerate(reasons, 1)]

    def test_a_diagnosis_answers_the_escalation_and_keeps_the_advisor_lease(self):
        self.advisor()
        self.ask("stuck")
        self.assertEqual(self.deliver("DIAGNOSIS")[0], 0)
        [(_, _, body)] = self.github.posted
        self.assertTrue(body.startswith("Diagnosis: round 1\nTier: top"))
        self.assertIn("ask the same advisor again", self.orca.sent[0][1])
        self.assertIsNotNone(self.tracking.lease("advisor"))
        self.assertIsNotNone(self.tracking.lease("reviewer"))
        self.assertIsNotNone(self.tracking.lease("coder"))

    def test_a_rerun_posts_once_and_a_follow_up_is_a_new_round(self):
        self.advisor()
        self.ask("stuck")
        self.deliver("DIAGNOSIS")
        self.deliver("DIAGNOSIS")
        self.ask("stuck")  # the coder's second Escalation comment
        self.tracking.comments[-1] = comment("Escalation 2: again")
        self.deliver("DIAGNOSIS")
        self.assertEqual([body.splitlines()[0] for _, _, body in self.github.posted],
                         ["Diagnosis: round 1", "Diagnosis: round 2"])
        self.assertEqual(len(self.orca.sent), 3)

    def test_a_diagnosis_needs_an_advisor_lease_and_an_escalation(self):
        code, output = self.deliver("DIAGNOSIS")
        self.assertIn("no advisor lease", output)
        self.advisor()
        self.assertEqual(self.deliver("DIAGNOSIS")[0], 1)
        self.assertEqual(self.github.posted, [])

    def test_a_failed_report_keeps_the_row_and_a_rerun_does_not_post_again(self):
        self.orca = FakeOrca(fail_send=True)
        self.assertEqual(self.deliver("PUSH")[0], 1)
        self.assertIsNotNone(self.tracking.lease("reviewer"))
        self.orca = FakeOrca()
        self.assertEqual(self.deliver("PUSH")[0], 0)
        self.assertEqual(len(self.github.posted), 1)
        self.assertEqual(len(self.orca.sent), 1)
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_another_session_cannot_deliver_the_verdict(self):
        code, output = self.deliver(dispatch="ctx_other")
        self.assertEqual(code, 1)
        self.assertIn("reviewer lease", output)
        self.assertEqual((self.github.posted, self.orca.sent), ([], []))
        self.assertIsNotNone(self.tracking.lease("reviewer"))


if __name__ == "__main__":
    unittest.main()
