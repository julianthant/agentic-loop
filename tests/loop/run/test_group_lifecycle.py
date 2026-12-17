from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.cli.done_scope import commit_problem
from fleet.github.branches import worker_branch_problem
from fleet.loop.run.inputs import TrackingError
from fleet.loop.decide.batch_admission import eligible_ticket
from fleet.loop.run.metadata import matches_plan, parse_body, with_closing


PLAN = {"issues": [11, 12], "pr_title": "feat(auth): verify email (#10)",
        "pr_body": "## Summary\nVerify email.\n\n## Resolved Issues\nCloses #11\nCloses #12"}


class GroupLifecycleTest(TestCase):
    def test_metadata_is_repeatable_and_closes_children_only(self):
        title, body = parse_body(11, "Title: Draft\n\nEvidence.\nCloses #12\nCloses #11\nCloses #12", PLAN)
        self.assertEqual(title, PLAN["pr_title"])
        self.assertEqual(body, "Evidence.\n\n## Resolved Issues\nCloses #11\nCloses #12")
        self.assertEqual(with_closing(11, title, body, PLAN), (title, body))
        self.assertTrue(matches_plan(11, {"title": title, "body": body}, PLAN))
        self.assertNotIn("Closes #10", body)

    def test_foreign_closing_forms_are_rejected(self):
        for text in ("Closing https://github.com/org/app/issues/10", "Fixing https://example.org/10",
                     "Resolving https://example.org/10", "Closes #10", "Fixes org/app#12"):
            with self.subTest(text=text), self.assertRaises(TrackingError):
                with_closing(11, "Draft", text, PLAN)
        with self.assertRaises(TrackingError):
            with_closing(12, "Draft", "Evidence", PLAN)

    def test_commit_history_checks_every_topic_commit(self):
        cases = [("feat(auth): add token (#11)\0test(auth): verify token (#12)\0", True),
                 ("feat(auth): add token (#11)\0oops\0", False),
                 ("unknown(auth): add token (#11)\0", False),
                 ("feat(auth): add token (#10)\0", False),
                 ("fix(auth): add token (#12)\n\nClosing https://example.org/10\0", False)]
        for log, valid in cases:
            with self.subTest(log=log), patch("fleet.cli.done_scope.git", return_value=(0, log)):
                self.assertEqual(commit_problem(Path("."), "main", "a" * 40, PLAN) is None, valid)

    def test_numbered_branches_keep_legacy_refs_and_refuse_invalid_refs(self):
        for branch in ("feat/11-token", "fix/10-11-12-email", "task/auth/token", "feasibility/auth/token"):
            with self.subTest(branch=branch):
                self.assertIsNone(worker_branch_problem(branch))
        for branch in ("main", "feat/11", "fix/11-../token", "feat/11-token/other", "other/11-token"):
            with self.subTest(branch=branch):
                self.assertTrue(worker_branch_problem(branch))

    def test_batch_admission_requires_all_blockers_closed(self):
        state = SimpleNamespace(repository="org/app", issue=11, tier="normal", branch="feat/10-11-12-token")
        ticket = SimpleNamespace(issue=11, open=True, card="Active", type="Task", labels=frozenset(),
                                 agent_state=None, tier="normal")
        info = SimpleNamespace(plan=PLAN, branch=state.branch, kind="backend")
        row = {"body": "Gate: task\nKind: backend\nOwned paths: fleet/**", "comments": [], "labels": []}
        for number, repo, closed, allowed in ((12, "org/app", False, False), (10, "org/app", False, False),
                                               (12, "other/app", False, False), (50, "org/app", False, False),
                                               (50, "other/app", True, True)):
            link = {"number": number, "state": "CLOSED" if closed else "OPEN",
                    "repository": {"nameWithOwner": repo}}
            with self.subTest(number=number, repo=repo, closed=closed):
                self.assertEqual(bool(eligible_ticket(state, row | {"blocked_by": [link]}, ticket, info)), allowed)
                self.assertFalse(eligible_ticket(state, row | {"blocked_by": [link], "blocked_by_stale": True}, ticket, info))
