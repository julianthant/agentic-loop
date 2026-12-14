import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.github.landing import LandingPulls

REPO = "example-org/example-app"
HEAD = "a" * 40


class ForceLandTest(unittest.TestCase):
    def setUp(self):
        self.pulls = LandingPulls(REPO, "task/a", "main")
        self.pull = {"number": 16, "state": "OPEN", "headRefOid": HEAD, "headRefName": "task/a",
                     "baseRefName": "main", "headRepository": {"nameWithOwner": REPO},
                     "isDraft": True, "mergeable": "MERGEABLE", "mergeStateStatus": "BLOCKED"}
        self.query = self.enterContext(patch.object(self.pulls.github, "graphql", side_effect=self.read))
        self.gh = self.enterContext(patch("fleet.github.landing.gh", side_effect=self.write))

    def read(self, query, variables):
        self.assertIn("MERGED", query)
        return {"repository": {"pullRequests": {"nodes": [self.pull.copy()]}}}

    def write(self, args, payload):
        if args[1] == "merge":
            self.pull["state"] = "MERGED"
            raise GitHubError("gh did not finish")
        self.pull["isDraft"] = False
        return SimpleNamespace(returncode=0)

    def test_timeout_after_merge_replays_without_another_write(self):
        with self.assertRaisesRegex(GitHubError, "did not finish"):
            self.pulls.force_merge(HEAD, lambda pull: None)
        self.assertEqual(self.pulls.force_merge(HEAD, self.fail)["state"], "MERGED")
        self.assertEqual([call.args[0] for call in self.gh.call_args_list], [
            ["pr", "ready", "16", "--repo", REPO],
            ["pr", "merge", "16", "--repo", REPO, "--admin", "--merge", "--match-head-commit", HEAD],
        ])

    def test_conflict_and_unknown_mergeability_refuse_before_ready(self):
        for fields, message in (({"mergeStateStatus": "DIRTY"}, "conflict"),
                                ({"mergeable": "CONFLICTING"}, "conflict"), ({"mergeable": "UNKNOWN"}, "unknown")):
            with self.subTest(fields=fields), patch.dict(self.pull, fields):
                with self.assertRaisesRegex(GitHubError, message):
                    self.pulls.force_merge(HEAD, self.fail)
        self.gh.assert_not_called()

    def test_base_change_while_making_ready_stops_the_merge(self):
        def retarget(args, payload):
            self.pull.update(baseRefName="other", isDraft=False)
            return SimpleNamespace(returncode=0)

        self.gh.side_effect = retarget
        with self.assertRaisesRegex(GitHubError, "base"):
            self.pulls.force_merge(HEAD, lambda pull: None)
        self.assertEqual([call.args[0][1] for call in self.gh.call_args_list], ["ready"])
