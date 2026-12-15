import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fleet.orca import Orca, OrcaError
from fleet.loop.run import worktree_drift
from fleet.orca.prune import WorktreeDrift
from tests.orca.support import Runner, ok
from tests.orca.test_adapter import LIST, NO_WORKTREES, TICKET_WORKTREE, fail

DRIFTED = ok({"worktrees": [
    {"path": "/repo", "branch": "refs/heads/main", "isMainWorktree": True, "linkedIssue": 1},
    {"path": "/wt/a", "branch": "refs/heads/feasibility/startup", "isMainWorktree": False, "linkedIssue": 1},
    {"path": "/wt/b", "branch": "refs/heads/task/b", "isMainWorktree": False, "linkedIssue": 2},
]})
SUFFIXED = ok({"worktree": {"path": "/wt/a-2", "branch": "refs/heads/task/a-2", "head": "abc"}})
REMOVE = ["orca", "worktree", "rm", "--worktree", "path:/wt/a-2", "--delete-branch", "--json"]


def ensure(runner, **callbacks):
    return Orca(runner).ensure_worktree(repo="/repo", branch="task/a", base="main", issue=1, **callbacks)


class WorktreeDriftTest(unittest.TestCase):
    def test_a_ticket_worktree_on_another_branch_is_found_by_its_record_and_not_recreated(self):
        runner = Runner(DRIFTED)
        with self.assertRaises(WorktreeDrift) as caught:
            ensure(runner)
        drift = caught.exception
        self.assertEqual(runner.calls, [LIST])
        self.assertEqual((drift.issue, drift.branch, drift.checked_out, drift.paths),
                         (1, "task/a", ("feasibility/startup",), ("/wt/a",)))
        self.assertEqual(drift.code, "branch_drift")
        self.assertRegex(str(drift), "#1.*task/a.*feasibility/startup")

    def test_repeated_retries_on_a_drifted_worktree_create_no_worktrees(self):
        runner = Runner(DRIFTED, DRIFTED, DRIFTED)
        for _ in range(3):
            with self.assertRaises(WorktreeDrift):
                ensure(runner, on_create=self.fail)
        self.assertEqual(runner.calls, [LIST] * 3)

    def test_another_tickets_worktree_on_the_branch_does_not_hide_this_tickets_drift(self):
        collision = ok({"worktrees": [
            {"path": "/wt/a", "branch": "refs/heads/spike/a", "isMainWorktree": False, "linkedIssue": 1},
            {"path": "/wt/b", "branch": "refs/heads/task/a", "isMainWorktree": False, "linkedIssue": 2},
        ]})
        runner = Runner(collision, collision, collision)
        with tempfile.TemporaryDirectory() as directory:
            accounts = SimpleNamespace(path=Path(directory) / "accounts.sqlite3")
            for _ in range(3):
                with self.assertRaises(WorktreeDrift) as caught:
                    worktree_drift.held_worktree(Orca(runner), accounts, "o/r", repo="/repo", branch="task/a",
                                                 base="main", issue=1, on_create=self.fail)
                self.assertEqual((caught.exception.checked_out, caught.exception.paths), (("spike/a",), ("/wt/a",)))
            [flag] = worktree_drift.flags(accounts.path)
        self.assertEqual(runner.calls, [LIST] * 3)
        self.assertEqual((flag["issue"], flag["branch"]), (1, "task/a"))
        self.assertIn("spike/a", flag["reason"])

    def test_a_worktree_linked_to_another_issue_does_not_hold_this_one(self):
        runner = Runner(ok({"worktrees": [{"path": "/wt/b", "branch": "refs/heads/task/b", "linkedIssue": 2}]}),
                        ok({}), TICKET_WORKTREE)
        self.assertEqual(ensure(runner), "/wt/a")
        self.assertEqual(runner.calls[1][1:3], ["worktree", "create"])

    def test_a_suffixed_create_removes_the_worktree_it_made_before_raising(self):
        for recorded in (True, False):
            with self.subTest(recorded=recorded):
                created, receipts = [], []
                callbacks = {"on_create": created.append,
                             "on_receipt": lambda *row: receipts.append(row)} if recorded else {}
                runner = Runner(NO_WORKTREES, SUFFIXED, ok({}))
                with self.assertRaisesRegex(OrcaError, "different branch") as caught:
                    ensure(runner, **callbacks)
                self.assertTrue(caught.exception.refused)
                self.assertEqual(runner.calls[1:], [runner.calls[1], REMOVE])
                self.assertEqual(runner.calls[1][1:3], ["worktree", "create"])
                self.assertEqual((created, receipts), ([], []))

    def test_a_suffixed_create_whose_removal_fails_is_reported_for_cleanup(self):
        created, receipts = [], []
        runner = Runner(NO_WORKTREES, SUFFIXED, fail("runtime_timeout"))
        with self.assertRaisesRegex(OrcaError, "different branch"):
            ensure(runner, on_create=created.append, on_receipt=lambda *row: receipts.append(row))
        self.assertEqual(runner.calls[2], REMOVE)
        self.assertEqual(created, ["/wt/a-2"])
        self.assertEqual(receipts, [("/wt/a-2", "task/a-2", "abc")])
