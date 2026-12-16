from .support import REPO
from .test_batch_proofs import BatchProofCase
from .test_batch_red import BatchRedCase


class BatchRedProofTest(BatchProofCase, BatchRedCase):
    def fail_batch(self, batch, *proofs):
        red = self.batch_run(batch, conclusion="failure")
        self.job_rows[201] = [self.job(red)]
        self.runs(red, *proofs)
        self.step("checking")
        return self.step()

    def test_red_batch_dispatches_no_proof(self):
        returned = self.fail_batch(self.reach("checking"))
        self.assertEqual((returned["stage"], returned["checks"], self.dispatches), ("returned", {}, []))
        self.assertEqual(self.store.ticket_round(REPO, 1).ci_rounds, 1)

    def test_unconfirmed_proof_does_not_hold_a_red_batch(self):
        batch = self.reach("checking")
        self.reply = "lost"
        self.runs(self.batch_run(batch))
        self.step()
        self.assertIn("not confirmed", self.step()["blockers"][0])
        red = self.batch_run(batch, conclusion="failure")
        self.job_rows[201] = [self.job(red)]
        self.runs(red)
        self.step("checking")
        self.assertEqual(self.step()["stage"], "returned")
        self.assertEqual(len(self.dispatches), 1)

    def test_red_batch_with_a_red_proof_splits_and_the_half_starts_without_proofs(self):
        self.add_members(2)
        batch = self.pinned()
        split = self.fail_batch(batch, self.manual(batch, conclusion="failure"))
        self.assertEqual((split["generation"], split["stage"], split["checks"]), (batch["generation"] + 1, "reserved", {}))
        self.assertEqual((self.issues(split), self.pending(split)), ([2], [[1]]))
        self.assertEqual(len(self.dispatches), 1)

    def test_red_proof_alone_holds_the_batch(self):
        batch = self.pinned()
        self.runs(self.pr_run, self.manual(batch, conclusion="failure"))
        held = self.step()
        self.assertEqual((held["stage"], held["generation"]), ("checking", batch["generation"]))
        self.assertEqual(held["blockers"], ["Extra proof package.yml run 300 attempt 1 ended with failure."])

    def assert_no_proof(self, held, reason):
        self.assertEqual((held["stage"], held["checks"], self.dispatches), ("checking", {}, []))
        self.assertIn(reason, held["blockers"][0])

    def test_missing_or_older_run_dispatches_no_proof_until_a_newer_attempt_passes(self):
        batch = self.reach("checking")
        self.runs(self.batch_run(batch, run_attempt=2, conclusion="failure"))
        self.step("checking")
        running = {"status": "in_progress", "conclusion": None}
        for runs in ((), (self.batch_run(batch),), (self.batch_run(batch, 200),), (self.batch_run(batch, run_attempt=2),),
                     (self.batch_run(batch, run_attempt=2, **running),)):
            with self.subTest(runs=[(run["id"], run["run_attempt"], run["conclusion"]) for run in runs]):
                self.runs(*runs)
                for _ in range(2):
                    self.assert_no_proof(self.step(), "does not show the recorded batch run attempt")
        self.runs(self.batch_run(batch, run_attempt=3))
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["id"], 300)
        self.assertEqual(len(self.dispatches), 1)

    def test_rerun_of_a_metadata_failure_dispatches_no_proof_until_a_new_run_passes(self):
        batch = self.reach("checking")
        red = self.batch_run(batch, conclusion="failure")
        self.job_rows[201] = [self.job(red, name="PR metadata")]
        self.runs(red)
        self.step("checking")
        self.assertEqual(self.step()["receipts"]["metadata_runs"], [201])
        self.runs(red | {"run_attempt": 2, "conclusion": "success"})
        self.assertEqual((self.step("checking")["checks"], self.dispatches), ({}, []))
        for _ in range(2):
            self.assert_no_proof(self.step(), "PR metadata failed")
        self.runs(red | {"run_attempt": 2, "conclusion": "success"}, self.batch_run(batch, 202))
        self.assertEqual(self.step("checking")["checks"]["package.yml"]["id"], 300)
        self.assertEqual(len(self.dispatches), 1)
