import unittest

from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok
from tests.orca.test_adapter import NO_WORKTREES


class WorktreeResidueTest(unittest.TestCase):
    def test_a_suffixed_creation_removes_the_exact_worktree_it_made(self):
        runner = Runner(NO_WORKTREES, ok({"worktree": {"path": "/wt/a-2", "branch": "refs/heads/task/a-2"}}),
                        ok({}))
        orca = Orca(runner)
        created = []
        with self.assertRaisesRegex(OrcaError, "different branch"):
            orca.ensure_worktree(repo="/repo", branch="task/a", base="main", issue=1, on_create=created.append)
        self.assertEqual(created, [])
        self.assertEqual(runner.calls[2], ["orca", "worktree", "rm", "--worktree", "path:/wt/a-2", "--delete-branch", "--json"])
