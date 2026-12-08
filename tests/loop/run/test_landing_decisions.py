from unittest.mock import patch

from fleet.github.checkout import git

from .test_landing import LandingCase


class LandingDecisionTest(LandingCase):
    def test_failed_merge_names_the_operation_without_command_output(self):
        self.review_push()

        def run_git(path, *args):
            if "merge" in args:
                return 1, f"fatal: could not update {self.worktree}/.git/index"
            return git(path, *args)

        with patch("fleet.github.landing.git", side_effect=run_git):
            self.check()
            [decision] = self.check()["decisions"]
        self.assertEqual(decision["reason"], "git merge failed during landing")
        self.assertEqual(self.remote_sha(), self.reviewed)

    def test_pr_targeting_the_wrong_base_keeps_the_rejection_reason(self):
        self.draft("CLEAN")
        self.pr["baseRefName"] = "wrong-base"
        self.review_push()
        self.check()
        self.check()
        [decision] = self.check()["decisions"]
        self.assertEqual(decision["reason"],
                         "ticket branch has a pull request targeting a different base or more than one pull request")
        self.assertTrue(self.pr["isDraft"])
