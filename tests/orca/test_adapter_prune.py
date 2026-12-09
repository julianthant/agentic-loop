import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fleet.orca import Orca
from tests.orca.support import Runner, ok
from tests.orca.test_adapter import fail


def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


class PruneTicketRefTest(unittest.TestCase):
    def test_a_deleted_ticket_branch_leaves_no_remote_tracking_ref_before_the_worktree_is_created(self):
        with TemporaryDirectory() as root:
            origin, main = Path(root, "origin.git"), Path(root, "main")
            git(root, "init", "--bare", "-b", "main", str(origin))
            git(root, "clone", str(origin), str(main))
            git(main, "commit", "--allow-empty", "-m", "init")
            git(main, "push", "origin", "main")
            git(main, "push", "origin", "main:refs/heads/task/a")
            git(main, "fetch", "origin")
            git(origin, "branch", "-D", "task/a")
            stale = subprocess.run(["git", "-C", str(main), "rev-parse", "--verify", "refs/remotes/origin/task/a"],
                                   capture_output=True)
            self.assertEqual(stale.returncode, 0)
            runner = Runner(fail("selector_not_found"), ok({"worktree": {"path": "/wt/a", "branch": "refs/heads/task/a"}}))
            Orca(runner).ensure_worktree(repo=str(main), branch="task/a", base="main", on_create=lambda path: None)
            gone = subprocess.run(["git", "-C", str(main), "rev-parse", "--verify", "refs/remotes/origin/task/a"],
                                  capture_output=True)
            self.assertNotEqual(gone.returncode, 0)
