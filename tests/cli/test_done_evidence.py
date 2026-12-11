import tempfile
import unittest
from pathlib import Path

from fleet.cli.done_evidence import evidence_names, evidence_problem
from fleet.github.checkout import git


def run(path, *args):
    code, output = git(path, "-c", "user.name=t", "-c", "user.email=t@t", *args)
    if code:
        raise AssertionError(output)
    return output


def comment(body, association="OWNER"):
    return {"body": body, "author_association": association}


BODY = "Outcome: x\n- [ ] Bench report (evidence: bench-report)\n- [ ] Screens (evidence: masked-screens)\n"


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.worktree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        run(self.worktree, "init", "-q", "-b", "task/a")
        (self.worktree / "a.txt").write_text("a")
        run(self.worktree, "add", "-A")
        run(self.worktree, "commit", "-qm", "work")
        self.measured = run(self.worktree, "rev-parse", "HEAD")
        run(self.worktree, "commit", "-q", "--allow-empty", "-m", "retry")
        self.head = run(self.worktree, "rev-parse", "HEAD")

    def problem(self, *comments, body=BODY):
        return evidence_problem(self.worktree, {"body": body, "comments": list(comments)}, self.head)

    def test_names_come_from_the_body_and_trusted_rulings_only(self):
        issue = {"body": BODY, "comments": [
            comment("Ruling: timing tickets measure on a rebased clone (evidence: timing-rebased-clone)"),
            comment("Ruling: outsider (evidence: ignored)", "NONE"),
            comment("A note (evidence: not-a-ruling)")]}
        self.assertEqual(evidence_names(issue), ["bench-report", "masked-screens", "timing-rebased-clone"])

    def test_a_ticket_without_evidence_items_is_unchanged(self):
        self.assertIsNone(self.problem(body="Outcome: x\n"))

    def test_each_name_needs_a_trusted_comment_naming_the_head(self):
        problem = self.problem(comment(f"Evidence: bench-report\n\nRun at {self.head}."),
                               comment(f"Evidence: masked-screens at {self.head}", "NONE"))
        self.assertIn("no evidence posted for masked-screens:", problem)
        self.assertNotIn("bench-report", problem)

    def test_an_abbreviated_head_or_a_commit_with_the_same_tree_counts(self):
        self.assertIsNone(self.problem(comment(f"## Evidence: bench-report\nAt {self.head[:10]}."),
                                       comment(f"Evidence: masked-screens\nTaken on {self.measured[:12]}.")))

    def test_a_comment_on_another_tree_or_a_short_sha_does_not_count(self):
        (self.worktree / "a.txt").write_text("b")
        run(self.worktree, "commit", "-qam", "change")
        self.head = run(self.worktree, "rev-parse", "HEAD")
        problem = self.problem(comment(f"Evidence: bench-report at {self.measured}"),
                               comment(f"Evidence: masked-screens at {self.head[:9]}"))
        self.assertIn("no evidence posted for bench-report, masked-screens:", problem)

    def test_a_ruling_adds_a_name_that_then_needs_its_own_comment(self):
        ruling = comment("Ruling: measure on a rebased clone (evidence: timing-rebased-clone)")
        posted = [comment(f"Evidence: {name} {self.head}") for name in ("bench-report", "masked-screens")]
        self.assertIn("timing-rebased-clone", self.problem(ruling, *posted))
        self.assertIsNone(self.problem(ruling, *posted, comment(f"Evidence: timing-rebased-clone\n{self.head}")))
