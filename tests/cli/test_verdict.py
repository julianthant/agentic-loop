import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.github.client import GitHubError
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


def record_verdicts(tracking):
    write, canonical = tracking.write, {}

    def recorded(body):
        owner = (body["dispatch"], body["terminal"])
        if body["action"] == "published":
            canonical[owner]["url"] = canonical[owner]["url"] or body["url"]
            return canonical[owner]
        if body["action"] != "verdict":
            return write(body)
        if owner in canonical:
            return canonical[owner]
        row = tracking.lease("reviewer")
        if row is None or (row["session"]["dispatch"], row["session"]["terminal"]) != owner:
            raise PermissionError("Current session does not own the reviewer lease")
        row["stage"] = "Verdict"
        canonical[owner] = {"accepted": True, "verdict": body["verdict"], "sha": body["commit"], "url": None,
                            "findings": body["findings"], "tier": row["session"]["tier"], "routed": False}
        return canonical[owner]
    tracking.write = recorded


class VerdictCommandTest(CommandCase):
    def setUp(self):
        super().setUp()
        self.tracking.leases.append(lease_row("reviewer", REVIEWER, commit=SHA))
        record_verdicts(self.tracking)
        self.github = FakeGitHub(self.tracking)
        findings = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        findings.write("1. Rename the helper.\n")
        findings.close()
        self.addCleanup(Path(findings.name).unlink)
        self.findings = findings.name

    def deliver(self, kind="FIX", *, round_no=None, **session):
        session = {"dispatch": "ctx_reviewer", "terminal": "pane-reviewer"} | session
        options = ("--round", str(round_no)) if round_no is not None else ()
        with patch("fleet.cli.verdict.GitHub", self.github):
            return self.invoke("verdict", kind, "--body-file", self.findings, *options, **session)

    def test_posts_the_canonical_result_once_and_mails_the_coder_once(self):
        self.assertEqual(self.deliver(), (0, "https://github.test/c/1\n"))
        self.assertEqual(self.github.posted, [
            ("team/project", 14, f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Rename the helper."),
        ])
        [message] = self.orca.mail.values()
        self.assertEqual((message["to"], message["body"]), ("pane-coder", "https://github.test/c/1"))
        self.assertEqual(self.tracking.lease("reviewer")["stage"], "Verdict")
        self.assertEqual(self.orca.closed, ["pane-reviewer"])
        Path(self.findings).write_text("1. A different finding.", encoding="utf-8")
        code, output = self.invoke("verdict", "PUSH", "--body-file", self.findings, dispatch="ctx_reviewer",
                                   terminal="pane-reviewer")
        self.assertEqual(code, 0, output)
        self.assertIn("already has the recorded verdict FIX", output)
        self.assertEqual((len(self.github.posted), len(self.orca.mail), self.orca.sent), (1, 1, []))

    def advisor(self):
        self.tracking.leases.append(lease_row("advisor", REVIEWER | {"tier": "top"}, commit=SHA) | {"stage": "Advising"})

    def ask(self, *reasons):
        self.tracking.comments += [comment(f"Escalation {i}: {reason}") for i, reason in enumerate(reasons, 1)]

    def test_a_diagnosis_answers_the_escalation_and_keeps_the_advisor_lease(self):
        self.advisor()
        self.ask("stuck")
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1, role="advisor")[0], 0)
        [(_, _, body)] = self.github.posted
        self.assertTrue(body.startswith("Diagnosis: round 1\nTier: top"))
        [message] = self.orca.mail.values()
        self.assertIn("fleet escalate 14 --reason", message["body"])
        self.assertIsNotNone(self.tracking.lease("advisor"))
        self.assertIsNotNone(self.tracking.lease("reviewer"))
        self.assertIsNotNone(self.tracking.lease("coder"))

    def test_two_outstanding_requests_keep_their_rounds_even_if_the_older_answer_retries(self):
        self.advisor()
        self.ask("first", "second")
        Path(self.findings).write_text("First cause.", encoding="utf-8")
        self.orca.fail_send = True
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 1)
        self.orca.fail_send = False
        Path(self.findings).write_text("Second cause.", encoding="utf-8")
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=2)[0], 0)
        Path(self.findings).write_text("First cause.", encoding="utf-8")
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 0)
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 0)
        self.assertEqual([(body.splitlines()[0], body.splitlines()[-1]) for _, _, body in self.github.posted],
                         [("Diagnosis: round 1", "First cause."), ("Diagnosis: round 2", "Second cause.")])
        self.assertEqual([message["subject"] for message in self.orca.mail.values()],
                         ["Diagnosis: round 2 for #14", "Diagnosis: round 1 for #14"])

    def test_a_diagnosis_needs_an_advisor_lease_and_an_escalation(self):
        code, output = self.deliver("DIAGNOSIS", round_no=1)
        self.assertIn("no advisor lease", output)
        self.advisor()
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 1)
        self.ask("stuck")
        self.assertEqual(self.deliver("DIAGNOSIS")[0], 1)
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=2)[0], 1)
        self.assertEqual(self.github.posted, [])

    def test_a_failed_coder_notice_does_not_block_recording_and_a_rerun_posts_nothing_new(self):
        self.orca = FakeOrca(fail_send=True)
        code, output = self.deliver("PUSH")
        self.assertEqual(code, 0, output)
        self.assertIn("could not notify the coder", output)
        self.orca = FakeOrca()
        self.assertEqual(self.deliver("PUSH")[0], 0)
        self.assertEqual((len(self.github.posted), len(self.orca.mail)), (1, 1))

    def test_a_comment_that_landed_with_a_lost_reply_is_reused(self):
        def lost(*args):
            FakeGitHub.comment(self.github, *args)
            raise GitHubError("comment reply lost")
        self.github.comment = lost
        self.assertNotEqual(self.deliver()[0], 0)
        del self.github.comment
        self.assertEqual(self.deliver()[0], 0)
        self.assertEqual(len(self.github.posted), 1)

    def test_another_session_cannot_deliver_the_verdict(self):
        code, output = self.deliver(dispatch="ctx_other")
        self.assertEqual(code, 1)
        self.assertIn("reviewer lease", output)
        self.assertEqual((self.github.posted, self.orca.sent), ([], []))
        self.assertIsNotNone(self.tracking.lease("reviewer"))


if __name__ == "__main__":
    unittest.main()
