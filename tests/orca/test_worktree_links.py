import unittest

from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok
from tests.orca.test_adapter import LIST, fail


class WorktreeLinksTest(unittest.TestCase):
    def test_reuse_repairs_missing_or_different_issue_on_the_matched_path(self):
        for fields in ({}, {"linkedIssue": 8}):
            with self.subTest(fields=fields):
                row = {"path": "/wt/a", "branch": "task/a", **fields}
                runner = Runner(ok({"worktrees": [row]}), ok({}))
                path = Orca(runner).ensure_worktree(repo="/repo", branch="task/a", base="main", issue=7)
                self.assertEqual(path, "/wt/a")
                self.assertEqual(runner.calls, [LIST, ["orca", "worktree", "set", "--worktree", "path:/wt/a",
                                                       "--issue", "7", "--json"]])

    def test_refused_issue_set_does_not_create_another_worktree(self):
        runner = Runner(ok({"worktrees": [{"path": "/wt/a", "branch": "task/a"}]}), fail("selector_not_found"))
        with self.assertRaisesRegex(OrcaError, "/wt/a.*issue.*7"):
            Orca(runner).ensure_worktree(repo="/repo", branch="task/a", base="main", issue=7)
        self.assertEqual(len(runner.calls), 2)

    def test_paired_pr_link_reads_current_value_before_writing(self):
        runner = Runner(ok({"worktree": {"linkedPR": 6}}), ok({}), ok({"worktree": {"linkedPR": 9}}))
        orca = Orca(runner, environment="paired")
        orca.link_pr("/wt/a", 9)
        orca.link_pr("/wt/a", 9)
        target = ["--worktree", "path:/wt/a"]
        suffix = ["--environment", "paired", "--json"]
        show = ["orca", "worktree", "show", *target, *suffix]
        self.assertEqual(runner.calls, [show, ["orca", "worktree", "set", *target, "--pr", "9", *suffix], show])

    def test_refused_pr_set_identifies_worktree_and_number(self):
        runner = Runner(ok({"worktree": {"linkedPR": None}}), fail("invalid_argument"))
        with self.assertRaisesRegex(OrcaError, "/wt/a.*pr.*9"):
            Orca(runner).link_pr("/wt/a", 9)
