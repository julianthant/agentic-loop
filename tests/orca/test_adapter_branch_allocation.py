import json
import tempfile
import unittest
from pathlib import Path

from fleet.github.checkout import git
from fleet.orca import Orca, OrcaError
from tests.orca.support import Runner, ok
from tests.orca.test_adapter import NO_WORKTREES


def created(result, request):
    return 0, json.dumps({"id": request, "ok": True, "result": result})


class BranchAllocationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = Path(directory.name)
        for args in (("init", "-b", "main"), ("-c", "user.name=T", "-c", "user.email=t@localhost",
                                               "commit", "--allow-empty", "-m", "base")):
            self.assertEqual(git(self.repo, *args)[0], 0)
        self.head = git(self.repo, "rev-parse", "HEAD")[1]
        self.assertEqual(git(self.repo, "update-ref", "refs/remotes/origin/task/a", self.head)[0], 0)

    def test_a_suffixed_branch_names_requested_and_allocated_branch_refs_and_request(self):
        runner = Runner(NO_WORKTREES, created({"worktree": {"path": "/wt/a-2", "branch": "refs/heads/task/a-2"}},
                                              "orca-request-7"), ok({}))
        with self.assertRaises(OrcaError) as caught:
            Orca(runner).ensure_worktree(repo=str(self.repo), branch="task/a", base="main", issue=1,
                                         on_create=lambda path: None)
        error = caught.exception
        self.assertTrue(error.refused)
        self.assertEqual(error.allocation, {"requested": "task/a", "allocated": "task/a-2", "local": "none",
                                            "remote": self.head, "request": "orca-request-7"})
        for part in ("task/a-2", "orca-request-7", self.head, "local ref none"):
            self.assertIn(part, str(error))
        self.assertEqual(runner.calls[-1][:5], ["orca", "worktree", "rm", "--worktree", "path:/wt/a-2"])

    def test_restart_without_creation_callbacks_still_reports_a_suffixed_branch(self):
        runner = Runner(NO_WORKTREES, created({"worktree": {"path": "/wt/a-2", "branch": "task/a-2"}},
                                              "restart-request"), ok({}))
        with self.assertRaisesRegex(OrcaError, "allocated task/a-2.*request restart-request"):
            Orca(runner).ensure_worktree(repo=str(self.repo), branch="task/a", base="main", issue=1)

    def test_a_resume_start_links_its_pull_request_so_orca_reuses_the_remote_branch(self):
        runner = Runner(NO_WORKTREES, created({"worktree": {"path": "/wt/a", "branch": "refs/heads/task/a",
                                                            "head": self.head}}, "resume-request"))
        receipts = []
        path = Orca(runner).ensure_worktree(repo=str(self.repo), branch="task/a", base="origin/task/a", issue=1,
                                            pr=56, on_create=lambda path: None,
                                            on_receipt=lambda *receipt: receipts.append(receipt))
        self.assertEqual(path, "/wt/a")
        self.assertEqual(receipts, [("/wt/a", "task/a", self.head)])
        create = runner.calls[1]
        self.assertEqual(create[create.index("--base-branch") + 1], "origin/task/a")
        self.assertEqual(create[create.index("--pr") + 1], "56")

    def test_a_resume_start_still_refuses_a_suffixed_branch(self):
        runner = Runner(NO_WORKTREES, created({"worktree": {"path": "/wt/a-2", "branch": "refs/heads/task/a-2"}},
                                              "resume-request"), ok({}))
        with self.assertRaisesRegex(OrcaError, "allocated task/a-2"):
            Orca(runner).ensure_worktree(repo=str(self.repo), branch="task/a", base="origin/task/a", issue=1, pr=56)

    def test_a_fresh_start_links_no_pull_request(self):
        runner = Runner(NO_WORKTREES, created({"worktree": {"path": "/wt/a", "branch": "task/a"}}, "fresh"))
        Orca(runner).ensure_worktree(repo=str(self.repo), branch="task/a", base="main", issue=1,
                                     on_create=lambda path: None)
        self.assertNotIn("--pr", runner.calls[1])
