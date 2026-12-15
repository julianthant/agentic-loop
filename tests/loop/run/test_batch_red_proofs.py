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
