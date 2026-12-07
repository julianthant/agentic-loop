from unittest.mock import patch

from fleet.github.checkout import git

from .test_review_rounds import ReviewCase
from .test_rounds import BRANCH, run


class LandingTest(ReviewCase):
    def setUp(self):
        super().setUp()
        self.remote = self.dir / "remote"
        self.remote.mkdir()
        self.command("init", "--bare", "-b", "main", path=self.remote)
        self.command("config", "user.name", "Fleet Tests")
        self.command("config", "user.email", "fleet@localhost")
        self.command("remote", "add", "origin", str(self.remote))
        self.command("switch", "-c", "main")
        self.commit_file("shared.txt", "base\n")
        self.command("switch", "-c", BRANCH)
        self.reviewed = self.commit_file("task.txt", "reviewed task\n")
        self.command("push", "origin", BRANCH)
        self.command("switch", "main")
        self.base = self.commit_file("shared.txt", "advanced base\n")
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)
        self.body = self.progress.with_name("pr-body.md")
        self.body.write_text("Reviewed task evidence.\n", encoding="utf-8")
        self.remote_head.side_effect = lambda repo, branch: self.remote_sha(branch)

    def command(self, *args, path=None):
        code, output = git(path or self.worktree, *args)
        self.assertEqual(code, 0, output)
        return output

    def commit_file(self, name, body):
        (self.worktree / name).write_text(body, encoding="utf-8")
        self.command("add", name)
        self.command("commit", "-m", f"Update {name}")
        return self.command("rev-parse", "HEAD")

    def remote_sha(self, branch=BRANCH):
        return self.command("rev-parse", f"refs/heads/{branch}", path=self.remote)

    def approve(self):
        self.push(self.reviewed)
        self.runs(run(self.reviewed, conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertTrue(self.verdict("PUSH", self.reviewed)["accepted"])
        for _ in range(4):
            self.check()

    def test_clean_merge_carries_review_without_a_coder_and_opens_one_draft(self):
        with patch("fleet.github.client.GitHub.graphql", return_value={
            "repository": {"pullRequests": {"nodes": []}},
        }), patch("fleet.github.client.GitHub.rest") as rest:
            rest.return_value = {"number": 16, "draft": True, "state": "open"}
            self.approve()
        merged_head = self.remote_sha()
        self.assertNotEqual(merged_head, self.reviewed)
        self.command("merge-base", "--is-ancestor", self.base, merged_head)
        self.command("merge-base", "--is-ancestor", self.reviewed, merged_head)
        self.assertEqual(self.command("diff", "--name-only", self.base, merged_head), "task.txt")
        self.assertEqual((self.ticket().state, self.leases(), self.coders()), ("landing", [], []))
        posts = [call for call in rest.call_args_list if call.args[:2] == ("POST", "repos/example-org/example-app/pulls")]
        self.assertEqual(len(posts), 1)
        self.assertTrue(posts[0].args[2]["draft"])
        self.assertNotIn("Closes", posts[0].args[2]["body"])
