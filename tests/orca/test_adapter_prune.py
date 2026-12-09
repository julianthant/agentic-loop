import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.orca import Orca
from tests.orca.support import Runner, ok
from tests.orca.test_adapter import fail

IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@t")


def run(path, *args):
    code, output = git(path, *args)
    assert code == 0, output
    return output


class PruneTicketRefTest(unittest.TestCase):
    def test_a_deleted_ticket_branch_leaves_no_remote_tracking_ref_before_the_worktree_is_created(self):
        with TemporaryDirectory() as root:
            origin, main = Path(root, "origin.git"), Path(root, "main")
            run(root, "init", "--bare", "-b", "main", str(origin))
            run(root, "clone", str(origin), str(main))
            run(main, *IDENTITY, "commit", "--allow-empty", "-m", "init")
            run(main, "push", "origin", "HEAD:refs/heads/main")
            run(main, "push", "origin", "HEAD:refs/heads/task/a")
            run(main, "fetch", "origin")
            ref = "refs/remotes/origin/task/a"
            self.assertEqual(git(main, "rev-parse", "--verify", ref)[0], 0)
            run(origin, "branch", "-D", "task/a")
            runner = Runner(fail("selector_not_found"), ok({"worktree": {"path": "/wt/a", "branch": "refs/heads/task/a"}}))
            Orca(runner).ensure_worktree(repo=str(main), branch="task/a", base="main", on_create=lambda path: None)
            self.assertNotEqual(git(main, "rev-parse", "--verify", ref)[0], 0)

    def test_a_fetch_that_times_out_still_creates_the_worktree(self):
        runner = Runner(fail("selector_not_found"), ok({"worktree": {"path": "/wt/a", "branch": "refs/heads/task/a"}}))
        with patch("fleet.orca.prune.git", side_effect=subprocess.TimeoutExpired("git", 120)):
            path = Orca(runner).ensure_worktree(repo="/repo", branch="task/a", base="main", on_create=lambda path: None)
        self.assertEqual(path, "/wt/a")
