from unittest.mock import patch

from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError

from tests.config import write_workflows
from tests.loop.decide.test_workflow_trigger import READY

from .support import REPO
from .test_batch_landing import PREFIX, BatchLandingCase
from .test_rounds import run

WORKFLOWS = f"repos/{REPO}/actions/workflows/"
KEYS = f'landing_batch_prefix = "{PREFIX}"\nlanding_batch_workflow = "batch.yml"\n'


class BatchProofCase(BatchLandingCase):
    def setUp(self):
        self.dispatches = []
        self.reply = "id"
        self.workflow_text = READY
        super().setUp()
        self.tracking.dispatch_workflow = self.workflow_read
        self.extras('{ "package.yml" = ["task.txt", "packages/**"], "docs.yml" = ["docs/**"] }')

    def extras(self, table):
        write_workflows(self.project.root, "package.yml", "docs.yml")
        self.configure(KEYS + f"landing_batch_extra_workflows = {table}\n")

    def workflow_read(self, repo, name):
        if self.workflow_text is None:
            raise TrackingError("no fresh workflow")
        return {"state": "active", "path": f".github/workflows/{name}", "default_branch": "main", "text": self.workflow_text}

    def github_rest(self, method, path, fields=None):
        if path.startswith(WORKFLOWS) and path.endswith("/dispatches"):
            if self.reply == "rejected":
                raise GitHubError("Unexpected inputs provided")
            self.dispatches.append((path.removeprefix(WORKFLOWS).split("/")[0], fields["ref"], fields["inputs"]))
            if self.reply == "lost":
                raise GitHubError("lost reply")
            return {"workflow_run_id": 300 + len(self.dispatches) - 1}
        return super().github_rest(method, path, fields)

    def runs(self, *runs):
        super().runs(run(self.reviewed, conclusion="success", event="push"), *runs)

    def key(self, workflow="package.yml"):
        return self.store.landing_batch()["checks"][workflow]["key"]

    def manual(self, batch, number=300, workflow="package.yml", **fields):
        title = f"Package proof {self.key(workflow)}"
        return self.batch_run(batch, number, event="workflow_dispatch", path=f".github/workflows/{workflow}",
                              pull_requests=[], display_title=title) | fields

    def pinned(self):
        batch = self.reach("checking")
        self.pr_run = self.batch_run(batch)
        self.runs(self.pr_run)
        self.step("checking")
        self.runs(self.pr_run, self.manual(batch, status="in_progress", conclusion=None))
        return self.step("checking")


class BatchProofTest(BatchProofCase):
    def test_selected_proof_is_dispatched_once_on_the_batch_branch_and_gates_testing(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch))
        sent = self.step("checking")
        key = self.key()
        self.assertRegex(key, "^[0-9a-f]{32}$")
        self.assertEqual(self.dispatches, [("package.yml", batch["branch"], {"fleet_batch": key})])
        self.assertEqual(sent["checks"], {"package.yml": {"ref": batch["branch"], "key": key, "id": 300, "attempt": None}})
        self.runs(self.batch_run(batch), self.manual(batch, status="in_progress", conclusion=None))
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["attempt"], 1)
        for _ in range(3):
            self.assertEqual(self.step("checking")["run"]["conclusion"], "success")
        self.runs(self.batch_run(batch), self.manual(batch))
        self.step("tested")
        self.assertEqual(len(self.dispatches), 1)

    def test_unmatched_paths_dispatch_nothing(self):
        self.extras('{ "docs.yml" = ["docs/**"] }')
        batch = self.reach("checking")
        self.runs(self.batch_run(batch))
        self.step("checking")
        self.assertEqual(self.step("tested")["checks"], {})
        self.assertEqual(self.dispatches, [])

    def test_lost_reply_reconciles_only_by_the_saved_key(self):
        batch = self.reach("checking")
        self.reply = "lost"
        self.runs(self.batch_run(batch))
        self.step()
        self.assertEqual(self.store.landing_batch()["checks"]["package.yml"]["id"], None)
        for _ in range(2):
            held = self.step()
            self.assertIn("not confirmed", held["blockers"][0])
        self.runs(self.batch_run(batch), self.manual(batch, 301, display_title="Package"))
        self.assertIn("cannot be tied", self.step()["blockers"][0])
        self.runs(self.batch_run(batch), self.manual(batch, 301), self.manual(batch, 302))
        self.assertIn("More than one", self.step()["blockers"][0])
        self.runs(self.batch_run(batch), self.manual(batch, 301))
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["id"], 301)
        self.assertEqual(len(self.dispatches), 1)

    def test_foreign_run_after_a_rejected_or_unsent_request_is_never_adopted(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch))
        self.reply = "rejected"
        self.step()
        with patch("fleet.loop.run.batch_proofs.dispatch", side_effect=SystemExit):
            for reply in ("rejected", "unsent"):
                with self.subTest(reply=reply):
                    self.runs(self.batch_run(batch), self.manual(batch, 301, display_title="Package proof manual"))
                    for _ in range(2):
                        held = self.step()
                        self.assertEqual(held["checks"]["package.yml"]["id"], None)
                        self.assertIn("cannot be tied", held["blockers"][0])
                    self.assertTrue(self.store.finish_batch(held))
                    self.batch_pulls = []
                    batch = self.reach("checking")
                    self.runs(self.batch_run(batch))
                    with self.assertRaises(SystemExit):
                        self.step()
        self.assertEqual(self.dispatches, [])

    def test_workflow_without_a_real_dispatch_trigger_reserves_nothing_until_corrected(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch))
        for text in ("run-name: ${{ inputs.fleet_batch }}\non: push  # workflow_dispatch fleet_batch\n",
                     READY.replace("${{ inputs.fleet_batch }}", "inputs.fleet_batch"),
                     READY.replace("${{ inputs.fleet_batch }}", "${{ inputs.fleet_batch_suffix }}"),
                     READY.replace("        required: true\n", "        required: true\n      label:\n        required: true\n")):
            with self.subTest(text=text):
                self.workflow_text = text
                held = self.step()
                self.assertEqual((held["checks"], held["blockers"]),
                                 ({}, ["Extra proof package.yml is not dispatchable from the default branch."]))
        self.workflow_text = None
        self.assertEqual(self.step()["blockers"], ["Evidence for the checking batch is unavailable."])
        self.assertEqual(self.dispatches, [])
        self.workflow_text = READY
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["id"], 300)
        self.assertEqual(len(self.dispatches), 1)

    def test_foreign_manual_run_before_dispatch_fails_closed(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch), self.batch_run(batch, 299, event="workflow_dispatch", pull_requests=[],
                                                         path=".github/workflows/package.yml"))
        self.assertIn("did not dispatch", self.step()["blockers"][0])
        self.assertEqual(self.dispatches, [])

    def test_red_or_cancelled_proof_holds_and_a_rerun_attempt_replaces_it(self):
        batch = self.pinned()
        for conclusion in ("failure", "cancelled"):
            with self.subTest(conclusion=conclusion):
                self.runs(self.pr_run, self.manual(batch, conclusion=conclusion))
                held = self.step()
                self.assertEqual(held["stage"], "checking")
                self.assertEqual(held["blockers"], [f"Extra proof package.yml run 300 attempt 1 ended with {conclusion}."])
        self.runs(self.pr_run, self.manual(batch, run_attempt=2, status="queued", conclusion=None))
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["attempt"], 2)
        self.runs(self.pr_run, self.manual(batch, run_attempt=2))
        self.step("checking")
        self.step("tested")
        self.assertEqual(len(self.dispatches), 1)

    def test_moved_base_rebuilds_and_dispatches_again_on_the_new_generation(self):
        old = self.pinned()
        old_key = self.key()
        self.command("switch", "main")
        self.commit_file("new.txt", "another change")
        self.command("push", "origin", "main")
        self.command("switch", old["members"][0]["branch"])
        new = self.step("reserved")
        self.assertEqual(new["checks"], {})
        self.batch_pulls = []
        for stage in ("admitted", "built", "published", "checking"):
            new = self.step(stage)
        self.runs(self.batch_run(new))
        self.step("checking")
        self.assertNotEqual(self.key(), old_key)
        self.assertEqual([sent[:2] for sent in self.dispatches], [("package.yml", old["branch"]), ("package.yml", new["branch"])])


class StaleRunCacheTest(BatchProofCase):
    def merge_once(self):
        self.batch_pulls[0].update(isDraft=False, mergeCommit=None, mergeable="MERGEABLE", mergeStateStatus="CLEAN",
                                   baseRefOid=self.base)
        required = {"name": "checks", "bucket": "pass", "link": "/actions/runs/201/job/1"}
        with patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [required])), \
                patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}), \
                patch("fleet.github.landing.LandingPulls.cli", side_effect=GitHubError("lost")) as cli:
            self.assertEqual(self.step()["stage"], "merging")
            cli.assert_called_once_with("merge", 40, "--merge", "--match-head-commit", self.store.landing_batch()["built_head"])

    def split(self, cached, fresh):
        task = run(self.reviewed, conclusion="success", event="push")
        self.tracking.commit_runs = lambda repo, sha: {str(item["id"]): item for item in (task, *cached)}
        self.tracking.fresh_runs = lambda repo, sha: {str(item["id"]): item for item in (task, *fresh)}

    def test_lost_reply_recovers_from_fresh_runs_the_cache_never_shows(self):
        batch = self.reach("checking")
        self.reply = "lost"
        pr_run = self.batch_run(batch)
        self.runs(pr_run)
        self.step()
        proof = self.manual(batch, 301, status="in_progress", conclusion=None)
        self.split([pr_run], [pr_run, proof])
        with patch.object(self.tracking, "fresh_runs", side_effect=TrackingError("stale")):
            held = self.step()
        self.assertEqual((held["checks"]["package.yml"]["id"], held["blockers"]),
                         (None, ["Evidence for the checking batch is unavailable."]))
        recovered = self.step("checking")["checks"]["package.yml"]
        self.assertEqual((recovered["id"], recovered["attempt"]), (301, 1))
        for _ in range(2):
            self.assertEqual(self.step("checking")["stage"], "checking")
        self.split([pr_run], [pr_run, proof | {"status": "completed", "conclusion": "success"}])
        self.step("tested")
        self.merge_once()
        self.assertEqual(len(self.dispatches), 1)

    def test_cached_red_attempt_does_not_hide_a_fresh_rerun(self):
        batch = self.pinned()
        red = self.manual(batch, conclusion="failure")
        self.split([self.pr_run, red], [self.pr_run, red | {"run_attempt": 2, "status": "in_progress", "conclusion": None}])
        rerun = self.step("checking")["checks"]["package.yml"]
        self.assertEqual((rerun["id"], rerun["attempt"]), (300, 2))
        self.assertEqual(self.step("checking")["stage"], "checking")
        self.split([self.pr_run, red], [self.pr_run, red | {"run_attempt": 2, "conclusion": "success"}])
        self.step("tested")
        self.merge_once()
        self.assertEqual(len(self.dispatches), 1)
