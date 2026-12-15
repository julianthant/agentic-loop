from unittest.mock import patch

from fleet.github.client import GitHubError

from .test_batch_landing import BatchLandingCase


class BatchSettleTest(BatchLandingCase):
    def tested(self):
        batch = self.reach("checking")
        self.sample = self.batch_run(batch)
        self.tracking.workflow_runs["201"] = self.sample
        self.step("checking")
        tested = self.step("tested")
        self.batch_pulls[0].update(isDraft=False, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                                   baseRefOid=self.base)
        self.check = {"name": "checks", "bucket": "pass", "link": "/actions/runs/201/job/1"}
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [self.check])))
        self.enterContext(patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}))
        self.cli = self.enterContext(patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")))
        return tested

    def test_rechecks_admission_required_pr_checks_and_extra_attempt(self):
        batch = self.tested()
        extra = self.batch_run(batch, 202, event="workflow_dispatch", path=".github/workflows/package.yml")
        self.tracking.workflow_runs["202"] = extra
        self.store.update_batch(batch, checks={"package.yml": {"id": 202, "attempt": 1}})
        for data, change in ((self.row, {"labels": [{"name": "held"}]}), (self.check, {"bucket": "fail"}),
                             (self.check, {"name": "other"}), (self.check, {"link": "/actions/runs/202/job/2"}),
                             (extra, {"head_sha": self.base}), (extra, {"run_attempt": 2}),
                             (extra, {"conclusion": "cancelled"}), (self.sample, {"run_attempt": 2})):
            with self.subTest(change=change), patch.dict(data, change):
                self.assertTrue(self.step()["blockers"])
                self.cli.assert_not_called()
        self.assertEqual(self.step()["stage"], "merging")
        self.cli.assert_called_once_with("merge", 40, "--merge", "--match-head-commit", batch["built_head"])

    def test_base_movement_discards_run_and_rebuilds_in_new_generation(self):
        old = self.tested()
        self.command("switch", "main")
        base = self.commit_file("new.txt", "another change")
        self.command("push", "origin", "main")
        self.command("switch", old["members"][0]["branch"])
        new = self.step("reserved")
        self.assertEqual((new["base"], new["members"], new["run"]), (base, old["members"], None))
        self.assertGreater(new["generation"], old["generation"])
        self.step("admitted")
        built = self.step("built")
        self.assertNotEqual(built["built_head"], old["built_head"])
        self.assertEqual(self.command("rev-parse", built["built_head"] + "^1", path=self.project.root), base)
        self.cli.assert_not_called()
