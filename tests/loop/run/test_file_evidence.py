from unittest.mock import patch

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

    def peer(self, number, *, touch=False, green=False):
        branch = f"task/peer-{number}"
        self.command("switch", "-c", branch, self.base if green else self.common)
        path = FILE if touch else f"peer-{number}.txt"
        (self.worktree / path).parent.mkdir(exist_ok=True)
        head = self.commit_file(path, "changed\n")
        self.command("push", "origin", branch)
        self.command("switch", BRANCH)
        self.tracking.branch_heads[branch] = head
        result = "success" if green else "failure"
        self.job_rows[number] = [job("checks", result)]
        self.errors[number] = [f"{FILE}:23: example failed"]
        return run(head, branch, result, number)

    def test_two_distinct_untouched_peers_park_until_same_job_passes_on_newer_base(self):
        first, second = self.peer(103), self.peer(104)
        self.red_task(first, second)
        self.assert_parked("ci_failed")
        self.comment.assert_called_once()
        for branch in ("task/peer-103", "task/peer-104"):
            self.assertIn(branch, self.comment.call_args.args[-1])
        green = self.peer(105, green=True)
        self.job_rows[105] = [job("different", "success")]
        self.runs(first, second, green)
        self.check()
        self.assert_parked("ci_failed")
        self.job_rows[105] = [job("checks", "success")]
        for _ in range(4):
            self.check()
        self.assertEqual((len(self.coders()), self.ticket().ci_rounds), (1, 0))
        self.comment.assert_called_once()

    def test_one_peer_and_a_rerun_are_not_two_branches(self):
        first = self.peer(103)
        self.red_task(first, first | {"id": 104, "run_number": 104})
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_peer_that_touches_the_file_does_not_count(self):
        self.red_task(self.peer(103), self.peer(104, touch=True))
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_task_that_touches_the_file_cannot_park_even_with_suite_evidence(self):
        (self.worktree / "tests").mkdir()
        self.reviewed = self.commit_file(FILE, "edited\n")
        self.command("push", "origin", BRANCH)
        self.tracking.branch_heads[BRANCH] = self.reviewed
        self.suite(self.common, FILE)
        self.red_task()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_static_annotation_on_a_test_file_is_not_a_failing_test(self):
        self.suite(self.common, FILE)
        self.job_rows[TASK_RUN] = [job("lint", "failure")]
        self.tracking.ci_errors = lambda repo, sha, cursor=None: {"jobs": [
            {"run_id": TASK_RUN, "name": "lint", "errors": [f"{FILE}:10: unused import"]}]}
        self.red_task()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_workflow_base_does_not_use_suite_fallback_on_coder_round(self):
        self.suite(self.common, FILE)
        self.red_task(self.base_run())
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_partial_error_read_cannot_prove_the_only_failure(self):
        self.suite(self.common, FILE)
        self.tracking.ci_errors = lambda repo, sha, cursor=None: {"jobs": [
            {"run_id": TASK_RUN, "name": "checks", "errors": [f"FAIL {FILE}"], "error": "log incomplete"}]}
        self.red_task()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_newer_green_run_supersedes_peer_red(self):
        first = self.peer(103)
        self.red_task(first, self.peer(104), first | {"id": 105, "run_number": 105, "conclusion": "success"})
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_not_run_at_merge_base_allows_new_peer_evidence_after_older_pass(self):
        self.suite(self.common)
        self.command("merge", "--no-edit", self.base)
        self.reviewed = self.command("rev-parse", "HEAD")
        self.command("push", "origin", BRANCH)
        self.tracking.branch_heads[BRANCH] = self.reviewed
        record_run(self.project.database, {
            "id": "unavailable", "sha": self.base, "started_at": 2, "duration": 0, "reason": "offline",
            "outcome": "not run", "red": [], "log": None,
        })
        self.common = self.base
        self.red_task(self.peer(103), self.peer(104))
        self.assert_parked("ci_failed")

    def test_unproven_landing_failure_retries_without_reading_required_checks(self):
        self.errors[TASK_RUN] = ["AssertionError: expected the saved value"]
        with patch("fleet.github.landing.LandingPulls.required_checks", return_value=(False, [])) as checks:
            self.red_landing()
        checks.assert_not_called()
        self.assertEqual((len(self.coders()), self.ticket().ci_rounds), (1, 1))

    def test_unmatched_required_check_still_vetoes_suite_proof(self):
        self.suite(self.common, FILE)
        with self.required(("PR metadata", "CI", "fail")):
            self.red_landing()
        self.assertEqual((len(self.coders()), self.ticket().ci_rounds), (1, 1))
