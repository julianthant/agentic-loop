from fleet.store.runs import record_run

from .test_landing_base_red import BaseRedCase, TASK_RUN, job
from .test_rounds import BRANCH, run

FILE = "tests/example.test.ts"


class FileEvidenceTest(BaseRedCase):
    def setUp(self):
        super().setUp()
        self.common = self.command("merge-base", self.base, self.reviewed)
        self.tracking.branch_heads[BRANCH] = self.reviewed
        self.errors = {TASK_RUN: [f"FAIL {FILE} > example"]}
        self.tracking.ci_errors = lambda repo, sha, cursor=None: {"jobs": [
            {"run_id": number, "name": "checks", "errors": lines, "error": None}
            for number, lines in self.errors.items()]}

    def suite(self, sha, *files):
        record_run(self.project.database, {
            "id": sha, "sha": sha, "started_at": 1, "duration": 1, "reason": None, "log": None,
            "outcome": "fail" if files else "pass", "red": [{"path": path, "error": "failed"} for path in files],
        })

    def red_task(self, *others):
        self.push(self.reviewed)
        self.runs(run(self.reviewed, number=TASK_RUN), *others)
        for _ in range(4):
            self.check()

    def test_suite_parks_coder_once_and_a_later_pass_resumes_once(self):
        self.suite(self.common, FILE)
        self.red_task()
        self.assert_parked("ci_failed")
        self.assertEqual(self.coders(), [])
        self.comment.assert_called_once()
        body = self.comment.call_args.args[-1]
        self.assertIn(FILE, body)
        self.assertIn(self.common, body)
        self.assertIn("full-suite", body)
        self.suite(self.base)
        for _ in range(4):
            self.check()
        self.assertEqual((len(self.coders()), self.ticket().ci_rounds), (1, 0))
        self.comment.assert_called_once()

    def test_landing_uses_ancestor_verdict(self):
        self.suite(self.common, FILE)
        self.red_landing()
        self.assert_parked("landing_retry")

    def test_newer_pass_supersedes_ancestor_failure(self):
        self.suite(self.common, FILE)
        self.suite(self.base)
        self.red_landing()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_a_second_red_job_without_files_prevents_parking(self):
        self.suite(self.common, FILE)
        self.job_rows[TASK_RUN].append(job("static", "failure"))
        self.red_task()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_every_failing_file_must_be_red_on_base(self):
        self.suite(self.common, FILE)
        self.errors[TASK_RUN].append("FAIL tests/other.test.ts")
        self.red_task()
        self.assertEqual(self.ticket().ci_rounds, 1)
