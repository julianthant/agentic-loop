import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.github.client import GitHub, GitHubError
from fleet.github.landing import LandingPulls
from fleet.post_signature import FLEET
from tests.github.fake import FakeGh
from tests.config import write_workflows


class GitHubClientTest(TestCase):
    def test_comment_posts_the_body_and_returns_its_url(self):
        gh = FakeGh()
        self.assertEqual(GitHub(gh).comment("team/project", 7, "Hello", by=FLEET), "https://example.test/comment")
        self.assertEqual(gh.calls, [("POST repos/team/project/issues/7/comments", {"body": "Hello\n\nPosted by Fleet"})])

    def test_card_field_resolves_the_option_and_skips_a_value_already_set(self):
        gh = FakeGh()
        github = GitHub(gh)
        github.set_card_field("CARD", "status", "Todo")
        github.set_card_field("CARD", "status", "Todo")
        self.assertEqual(gh.names(), ["CardField", "SetCardField", "CardField"])
        self.assertEqual(gh.calls[1][1]["input"], {"projectId": "BOARD", "itemId": "CARD", "fieldId": "STATUS",
                                                   "value": {"singleSelectOptionId": "todo"}})

    def test_failed_calls_raise_with_github_message(self):
        with self.assertRaisesRegex(GitHubError, "Validation Failed"):
            GitHub(FakeGh(fail={"issue"})).rest("POST", "repos/team/project/issues", {})
        with self.assertRaisesRegex(GitHubError, "AddCard refused"):
            GitHub(FakeGh(fail={"AddCard"})).graphql("mutation AddCard { x }", {})

    def test_a_gh_that_cannot_run_is_a_github_error(self):
        with patch("fleet.github.client.subprocess.run", side_effect=OSError("no gh")):
            with self.assertRaisesRegex(GitHubError, "gh did not finish"):
                GitHub().comment("team/project", 7, "Hello", by=FLEET)

    def test_landing_checks_branch_protection_and_rulesets(self):
        pulls = LandingPulls("team/project", "task/change", "release/main")
        classic = {"baseRef": {"branchProtectionRule": {
            "requiresStatusChecks": True, "requiredStatusCheckContexts": ["PR metadata"]}}}
        with patch("fleet.github.landing.gh", return_value=SimpleNamespace(returncode=0,
                                                                          stdout=b"PR metadata\nchecks\n")) as cli:
            self.assertTrue(pulls.requires_check("PR metadata", classic))
            cli.assert_not_called()
            self.assertTrue(pulls.requires_check("PR metadata", {}))
            self.assertIn("repos/team/project/rules/branches/release%2Fmain", cli.call_args.args[0])
            self.assertFalse(pulls.requires_check("other", {}))
            cli.return_value.returncode = 1
            with self.assertRaisesRegex(GitHubError, "base branch rules unavailable"):
                pulls.requires_check("PR metadata", {})


def project(root):
    write_workflows(Path(root), "release.yml")
    Path(root, "fleet.toml").write_text(
        'repository = "team/project"\nboard = 1\nbase_branch = "main"\ntask_ci_workflow = "ci.yml"\n'
        'release_workflow = "release.yml"\nstaging_branch = "staging"\nproduction_branch = "prod"\n'
        '[hosts.mac]\ncheckout = "project"\n', encoding="utf-8")
    return Path(root)


class DeleteBranchTest(TestCase):
    def setUp(self):
        self.root = project(self.enterContext(tempfile.TemporaryDirectory()))
        self.calls = []

    def gh(self, code=0, body=None):
        def run(args, payload):
            self.calls.append(args)
            return SimpleNamespace(returncode=code, stdout=b"" if body is None else json.dumps(body).encode(),
                                   stderr=b"")
        return run

    def test_deletes_the_branch_ref(self):
        self.assertTrue(GitHub(self.gh()).delete_branch("team/project", "task/a b", self.root))
        self.assertEqual(self.calls, [["api", "--method", "DELETE", "repos/team/project/git/refs/heads/task/a%20b"]])

    def test_a_branch_already_gone_counts_as_deleted(self):
        github = GitHub(self.gh(1, {"message": "Reference does not exist"}))
        self.assertFalse(github.delete_branch("team/project", "task/a", self.root))
        with self.assertRaisesRegex(GitHubError, "Forbidden"):
            GitHub(self.gh(1, {"message": "Forbidden"})).delete_branch("team/project", "task/a", self.root)

    def test_refuses_the_projects_base_staging_and_production_branches_and_other_repositories(self):
        for repo, branch in (("team/project", "main"), ("team/project", "staging"), ("team/project", "prod"),
                             ("team/other", "task/a")):
            with self.subTest(branch=branch), self.assertRaises(GitHubError):
                GitHub(self.gh()).delete_branch(repo, branch, self.root)
        self.assertEqual(self.calls, [])
