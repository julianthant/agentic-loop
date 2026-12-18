from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import advise
from fleet.cli.done_evidence import POSTED
from fleet.post_signature import FLEET, signed
from fleet.github.tickets import issue_receipt
from fleet.loop.decide.approval import approvals
from fleet.loop.escalation import escalations, evidence, has_ci_reset, has_fix_reset, transitioned
from fleet.loop.run.briefs import ruling_lines
from fleet.loop.run.followups import approves_head, rulings
from fleet.loop.run.gates import gate_pending
from fleet.loop.run.settlement import posted
from fleet.store.verdicts import legacy_verdicts
from fleet.tracking.api.ci_skips import SCOPE, heading, published_reason

SHA = "a" * 40
OTHER = "b" * 40
CODER = "Posted by Claude (coder)"
REVIEWER = "Posted by Codex (reviewer)"
ADVISOR = "Posted by Grok (advisor)"


def row(body, at="2026-12-18T10:00:00+00:00", url="https://example.test/c"):
    return {"body": body, "author_association": "OWNER", "created_at": at, "updated_at": at, "html_url": url}


def both(body, by):
    return [row(body), row(signed(body, by))]


class SignedCommentParsersTest(TestCase):
    def test_escalations_and_their_transition_read_the_same_with_or_without_a_signature(self):
        for comment in both("Escalation 2: handoff to hard\nTransition: hard", CODER):
            self.assertEqual(list(escalations([comment])), [2])
            self.assertTrue(transitioned(comment))
        for comment in both("Escalation 1: stuck\nHead: " + SHA, CODER):
            self.assertFalse(transitioned(comment))

    def test_an_escalation_retry_recognises_its_earlier_comment(self):
        body = advise.escalation_body(1, "stuck", SHA)
        for comment in both(body, CODER):
            self.assertEqual(advise.next_round([comment], "stuck", SHA, retry=True), 1)
            with patch.object(advise, "GitHub") as github:
                self.assertEqual(advise.escalate("o/r", 3, [comment], 1, "stuck", SHA, CODER), comment["html_url"])
            github.assert_not_called()

    def test_an_escalation_naming_another_request_is_still_refused(self):
        for comment in both(advise.escalation_body(1, "other", SHA), CODER):
            with self.assertRaisesRegex(advise.TrackingError, "different request"):
                advise.escalate("o/r", 3, [comment], 1, "stuck", SHA, CODER)

    def test_rulings_and_resets_read_line_two_with_or_without_a_signature(self):
        for comment in both("Ruling: retry CI\nResets: CI count", FLEET):
            self.assertTrue(has_ci_reset([comment], 0))
        for comment in both("Ruling: retry review\nResets: FIX count", FLEET):
            self.assertTrue(has_fix_reset([comment], 0))
            self.assertEqual(rulings([comment]), [comment])
            self.assertEqual(ruling_lines(_Progress(), [comment])[1], comment["body"])

    def test_approvals_and_gates_read_the_same_with_or_without_a_signature(self):
        for comment in both(f"Ruling: approved {SHA}", FLEET):
            self.assertEqual(list(approvals([comment])), [SHA])
            self.assertTrue(approves_head(comment))
        for comment in both(f"Ruling: design gate cleared for {SHA}", FLEET):
            self.assertIsNone(gate_pending("design", [comment], SHA))

    def test_verdict_and_diagnosis_markers_count_with_or_without_a_signature(self):
        escalation = row("Escalation 1: stuck\nHead: " + SHA, at="2026-12-18T09:00:00+00:00")
        for fix in both(f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\nFix it", REVIEWER):
            _, fixes, _ = evidence([fix], [], tier="normal", since=0, branch="b", head=None, workflow="ci.yml")
            self.assertEqual(list(fixes), [SHA])
        for diagnosis in both("Diagnosis: round 1\nTier: hard\n\nThe cause", ADVISOR):
            fix = row(f"REVIEW VERDICT: FIX {OTHER}\nTier: normal\n\nAgain", at="2026-12-18T11:00:00+00:00")
            _, _, failed = evidence([escalation, diagnosis, fix], [], tier="normal", since=0, branch="b", head=None,
                                    workflow="ci.yml")
            self.assertEqual(list(failed), [OTHER])

    def test_canonical_verdict_findings_exclude_the_signature(self):
        body = f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\nFix the race\n\nAnd the test"
        for comment in both(body, REVIEWER):
            self.assertEqual(legacy_verdicts([comment], SHA), [("FIX", "Fix the race\n\nAnd the test", comment["html_url"])])

    def test_publication_matching_finds_a_comment_posted_before_an_uncertain_reply(self):
        body = f"REVIEW VERDICT: PUSH {SHA}\nTier: normal\n\nLooks right"
        for comment in both(body, REVIEWER):
            self.assertEqual(posted([comment], body), comment["html_url"])
        self.assertIsNone(posted([row(signed(body + " more", REVIEWER))], body))

    def test_a_ci_skip_reason_reads_the_same_with_or_without_a_signature(self):
        for comment in both(f"{heading(SHA)}\n\nReason: flaky runner\n\n{SCOPE}", FLEET):
            self.assertEqual(published_reason(comment["body"], SHA), "flaky runner")

    def test_evidence_first_lines_are_unchanged_by_a_signature(self):
        for comment in both(f"Evidence: diagnosis\n\nBase {SHA}", CODER):
            self.assertEqual(POSTED.match(comment["body"])[1], "diagnosis")

    def test_an_issue_receipt_finds_its_marker_with_or_without_a_signature(self):
        marker = "<!-- fleet-runner:7:green:12 -->"
        for comment in both(f"fixed at {SHA}\n\n{marker}", FLEET):
            self.assertTrue(issue_receipt(_Receipt(comment["body"]), "o/r", 12, marker)["posted"])


class _Progress:
    def stat(self):
        return SimpleNamespace(st_mtime=0)


class _Receipt:
    def __init__(self, body):
        self.body = body

    def graphql(self, query, variables):
        comments = {"nodes": [{"body": self.body, "viewerDidAuthor": True}],
                    "pageInfo": {"hasPreviousPage": False, "startCursor": None}}
        return {"repository": {"issue": {"state": "OPEN", "body": "", "viewerDidAuthor": True,
                                         "labels": {"nodes": []}, "comments": comments}}}
