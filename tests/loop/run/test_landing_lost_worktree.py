import shutil

from fleet.github.checkout import git

from .test_landing import LandingCase
from .test_rounds import BRANCH


class LostLandingWorktreeTest(LandingCase):
    def lose_worktree(self):
        self.review_push()
        self.orcas["mac"].environment = "local"
        self.project.hosts["mac"] = str(self.project.root)
        shutil.rmtree(self.worktree)

    def test_a_lost_worktree_is_recreated_from_the_remote_task_branch_and_lands(self):
        self.lose_worktree()
        self.check()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.landing_base), ("landing", self.base))
        self.assertEqual(git(self.worktree, "symbolic-ref", "HEAD"), (0, f"refs/heads/{BRANCH}"))
        self.command("merge-base", "--is-ancestor", self.reviewed, ticket.head_sha)
        self.command("merge-base", "--is-ancestor", self.base, ticket.head_sha)
        self.assertEqual(self.check()["decisions"], [])

    def test_deleted_linked_worktree_is_recreated_without_pruning_other_registrations(self):
        self.lose_worktree()
        root = self.project.root
        other = self.dir / "other"
        self.command("fetch", "origin", BRANCH, path=root)
        for path, branch in ((other, "other"), (self.worktree, BRANCH)):
            self.command("worktree", "add", "-b", branch, str(path), self.reviewed, path=root)
            shutil.rmtree(path)
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(self.command("symbolic-ref", "HEAD"), f"refs/heads/{BRANCH}")
        self.assertIn("branch refs/heads/other", self.command("worktree", "list", "--porcelain", path=root))

    def test_live_branch_in_another_worktree_is_left_alone(self):
        self.lose_worktree()
        root = self.project.root
        other = self.dir / "live"
        self.command("fetch", "origin", BRANCH, path=root)
        self.command("worktree", "add", "-b", BRANCH, str(other), self.reviewed, path=root)
        self.check()
        self.assertEqual(self.ticket().state, "push")
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.command("symbolic-ref", "HEAD", path=other), f"refs/heads/{BRANCH}")

    def test_a_remote_head_other_than_the_recorded_head_refuses_with_one_decision(self):
        self.lose_worktree()
        self.command("fetch", "origin", BRANCH, path=self.project.root)
        moved = self.command("-c", "user.name=T", "-c", "user.email=t@localhost", "commit-tree",
                             f"{self.reviewed}^{{tree}}", "-p", self.reviewed, "-m", "moved", path=self.project.root)
        self.command("push", "origin", f"{moved}:refs/heads/{BRANCH}", path=self.project.root)
        self.remote_head.side_effect = lambda repo, branch: self.reviewed if branch == BRANCH else self.remote_sha(branch)
        for _ in range(3):
            self.check()
        [decision] = self.check()["decisions"]
        self.assertEqual((decision["issue"], decision["reason"], self.ticket().state),
                         (1, "the remote task branch no longer matches the recorded landing head", "push"))
        self.assertFalse(self.worktree.exists())
        self.assertEqual(self.remote_sha(), moved)
