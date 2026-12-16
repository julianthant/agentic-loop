from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError

from .test_batch_proofs import BatchProofCase


class BatchProofSettleTest(BatchProofCase):
    def setUp(self):
        super().setUp()
        batch = self.pinned()
        self.extra = self.manual(batch)
        self.runs(self.pr_run, self.extra)
        self.step("checking")
        self.batch = self.step("tested")
        self.batch_pulls[0].update(isDraft=False, mergeCommit=None, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                                   baseRefOid=self.base)
        required = {"name": "checks", "bucket": "pass", "link": "/actions/runs/201/job/1"}
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [required])))
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}))
        self.cli = self.enterContext(patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")))

    def test_a_second_proof_run_in_either_order_blocks_the_merge(self):
        for number in (299, 301):
            with self.subTest(number=number):
                self.runs(self.pr_run, self.extra, self.manual(self.batch, number))
                held = self.step()
                self.assertEqual(held["stage"], "tested")
                self.assertEqual(held["blockers"], ["More than one package.yml run exists on the batch head."])
                self.cli.assert_not_called()
        self.runs(self.pr_run, self.extra)
        self.assertEqual(self.step()["stage"], "merging")
        self.cli.assert_called_once_with("merge", 40, "--merge", "--match-head-commit", self.batch["built_head"])

    def test_merge_reads_fresh_runs_so_a_rerun_the_cache_missed_returns_to_checking(self):
        cached = dict(self.tracking.workflow_runs)
        rerun = self.extra | {"run_attempt": 2, "status": "in_progress", "conclusion": None}
        self.tracking.commit_runs = lambda repo, sha: cached
        self.tracking.fresh_runs = lambda repo, sha: cached | {"300": rerun}
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["attempt"], 1)
        self.cli.assert_not_called()

    def test_unavailable_fresh_runs_hold_the_merge(self):
        with patch.object(self.tracking, "fresh_runs", side_effect=TrackingError("stale"), create=True):
            for _ in range(2):
                held = self.step()
                self.assertEqual((held["stage"], held["blockers"]), ("tested", ["Final batch proof unavailable."]))
        self.cli.assert_not_called()
        self.assertEqual(self.step()["stage"], "merging")
        self.cli.assert_called_once_with("merge", 40, "--merge", "--match-head-commit", self.batch["built_head"])
