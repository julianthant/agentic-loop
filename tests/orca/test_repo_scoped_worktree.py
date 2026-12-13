import unittest

from fleet.orca import Orca, OrcaError
from tests.orca.support import ok
from tests.orca.test_adapter import fail


class RepoScopedWorktreeTest(unittest.TestCase):
    def setUp(self):
        self.worktrees = {
            "path:/repo-a": [{"branch": "refs/heads/task/shared", "path": "/workspaces/repo-a/task-shared"}],
            "path:/repo-b": [{"branch": "refs/heads/task/shared", "path": "/workspaces/repo-b/task-shared"}],
        }

    def run_orca(self, argv, timeout):
        if argv[1:3] == ["worktree", "show"] and "branch:task/shared" in argv:
            return fail("selector_ambiguous")
        self.assertEqual(argv[1:3], ["worktree", "list"])
        repo = argv[argv.index("--repo") + 1]
        return ok({"worktrees": [dict(row, linkedIssue=1) for row in self.worktrees[repo]]})

    def ensure(self, repo):
        return Orca(self.run_orca).ensure_worktree(repo=repo, branch="task/shared", base="main", issue=1)

    def test_same_branch_in_two_repositories_resolves_to_each_repository(self):
        self.assertEqual(self.ensure("/repo-a"), "/workspaces/repo-a/task-shared")
        self.assertEqual(self.ensure("/repo-b"), "/workspaces/repo-b/task-shared")

    def test_missing_branch_after_creation_reports_no_ticket_worktree(self):
        self.worktrees["path:/repo-a"] = [{"branch": "refs/heads/main", "path": "/repo-a", "isMainWorktree": True}]

        def run(argv, timeout):
            if argv[1:3] == ["worktree", "create"]:
                return ok({})
            return self.run_orca(argv, timeout)

        with self.assertRaisesRegex(OrcaError, "branch task/shared has no ticket worktree"):
            Orca(run).ensure_worktree(repo="/repo-a", branch="task/shared", base="main", issue=1)
