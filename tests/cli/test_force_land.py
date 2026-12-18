from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.post_signature import signed
from fleet.store import open_project
from tests.cli.controls_support import REPO, ControlsCase

HEAD = "a" * 40
ARGS = ("force-land", "7", "--reason", "Provider offline")


class ForceLandTest(ControlsCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [coder] = self.leases()
        with open_project(self.database) as store:
            store.complete_round(REPO, 7, dispatch=coder.session.dispatch, terminal=coder.session.terminal,
                                 branch="task/a", worktree="/saved", pushed=HEAD)
            store.set_operator_digest(sha256(b"private").hexdigest())
        self.enterContext(patch.dict("os.environ", {"FLEET_OPERATOR_TOKEN": "private"}))
        self.pull = {"number": 16, "state": "OPEN", "headRefName": "task/a", "baseRefName": "main",
                     "headRefOid": HEAD, "headRepository": {"nameWithOwner": REPO}, "mergeable": "MERGEABLE",
                     "isDraft": False, "title": "Task", "body": "Closes #7"}
        self.comments = self.tracking.rows[0]["comments"] = []
        self.query = self.enterContext(patch("fleet.github.client.GitHub.graphql", return_value={
            "repository": {"pullRequests": {"nodes": [self.pull]}}}))
        self.comment = self.enterContext(patch("fleet.github.client.GitHub.comment", side_effect=self.post))
        self.gh = self.enterContext(patch("fleet.github.landing.gh", side_effect=self.merge))
        self.enterContext(patch("fleet.finish.owned.remove_one"))

    def post(self, repo, issue, body, *, by):
        self.assertEqual((repo, issue, by), (REPO, 7, "Posted by Fleet"))
        self.comments.append({"body": signed(body, by), "author_association": "OWNER"})

    def merge(self, args, payload):
        self.assertEqual(len(self.comments), 1)
        self.assertIn("Provider offline", self.comments[0]["body"])
        self.assertEqual(args, ["pr", "merge", "16", "--repo", REPO, "--admin", "--merge",
                                "--match-head-commit", HEAD])
        if self.gh.call_count == 1:
            raise GitHubError("timeout before merge")
        self.pull["state"] = "MERGED"
        return SimpleNamespace(returncode=0)

    def test_authenticated_retry_posts_one_reason_before_the_pinned_merge(self):
        self.assertIn("timeout before merge", self.fleet(*ARGS)[2])
        self.assertEqual(self.fleet(*ARGS)[0], 0)
        self.assertEqual(self.comment.call_count, 1)

    def test_wrong_head_base_or_source_cannot_be_merged(self):
        for fields in ({"headRefOid": "b" * 40}, {"baseRefName": "other"},
                       {"headRepository": {"nameWithOwner": "other/fork"}}):
            with self.subTest(fields=fields), patch.dict(self.pull, fields):
                self.assertEqual(self.fleet(*ARGS)[0], 1)
        self.comment.assert_not_called()
        self.gh.assert_not_called()

    def test_no_worker_or_self_supplied_digest_can_authorize_a_merge(self):
        for env in ({"FLEET_ROLE": "coder"}, {"FLEET_ROLE": "reviewer"}, {"FLEET_OPERATOR_TOKEN": ""},
                    {"FLEET_OPERATOR_TOKEN": "wrong", "FLEET_OPERATOR_TOKEN_SHA256": sha256(b"wrong").hexdigest()},
                    {"FLEET_API_TOKEN": "private"}):
            with self.subTest(keys=list(env)), patch.dict("os.environ", env):
                self.assertEqual(self.fleet(*ARGS)[0], 1)
        self.query.assert_not_called()
