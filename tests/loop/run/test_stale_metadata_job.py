from .test_metadata_recheck import FAILED_AT, PASSED_AT, REWRITTEN_AT, MetadataCase, check, job, landing
from .test_rounds import run


class StaleMetadataJobTest(MetadataCase):
    def test_a_stale_metadata_job_on_the_task_run_lands_once_another_workflow_passes_metadata(self):
        self.approve()
        head = self.remote_sha()
        old = run(head, number=102, created_at=FAILED_AT)
        self.runs(old)
        self.tracking.jobs = lambda repo, run_id: [job() | {"status": "completed"}]
        self.required = [check(bucket="pending")]
        self.edit()
        self.assert_waiting("landing", rounds=0)
        self.runs(old, landing(head, number=103, path=".github/workflows/pr.yml"))
        self.required = [check(bucket="pass", at=PASSED_AT, run=103)]
        self.check()
        [merge] = self.merges()
        self.assertEqual(merge[-2:], ["--match-head-commit", head])
        self.assertEqual((self.ticket().ci_rounds, self.coders()), (0, []))

    def test_a_run_created_in_the_same_second_as_the_write_is_the_edit_run(self):
        self.approve()
        head = self.remote_sha()
        self.required = [check(bucket="pass", at=PASSED_AT)]
        self.edit()
        self.polls(4)
        self.assertEqual(self.merges(), [])
        self.runs(landing(head, REWRITTEN_AT))
        self.check()
        self.assertEqual(len(self.merges()), 1)
