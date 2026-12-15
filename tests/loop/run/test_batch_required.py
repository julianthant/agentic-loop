from unittest.mock import patch

from fleet.loop.run import landing_tracking

from .support import REPO
from .test_batch_red import NO_RUNNER, SETUP, BatchRedCase


class BatchRequiredCase(BatchRedCase):
    def green_batch(self, state="BLOCKED"):
        batch = self.publish()
        self.tracking.workflow_runs["201"] = self.batch_run(batch)
        self.step("checking")
        self.step("tested")
        self.batch_pulls[0].update(isDraft=False, mergeable="MERGEABLE", mergeStateStatus=state, baseRefOid=self.base)
        return batch

    def fail_required(self, batch, number, *steps, **job):
        sample = self.batch_run(batch, number, conclusion="failure", path=f".github/workflows/other-{number}.yml")
        self.tracking.workflow_runs[str(number)] = sample
        self.job_rows[number] = [self.job(sample, *steps, **job)]
        return self.required_row(number, self.job_rows[number][0]["name"])

    def required_row(self, number, name, bucket="fail", job=None):
        return {"name": name, "bucket": bucket, "link": f"/actions/runs/{number}/job/{job or number * 10 + 1}"}

    def step_required(self, *rows, pending=False):
        self.required.return_value = pending, list(rows)
        with (patch("fleet.github.landing.LandingPulls.required_contexts", return_value={"checks"}),
              patch("fleet.github.landing.LandingPulls.cli") as cli):
            found = self.step()
            cli.assert_not_called()
        return found

    def required_failure(self, *steps, state="BLOCKED", job=None):
        batch = self.green_batch(state)
        return self.step_required(self.fail_required(batch, 202, *steps, **job or {}))

    def assert_untouched(self, batch, held, stage="tested"):
        self.assertTrue(held["blockers"])
        self.assertEqual((held["generation"], held["stage"], held["members"], held["receipts"]),
                         (batch["generation"], stage, batch["members"], batch["receipts"]))
        self.assertEqual({(state.state, state.ci_rounds) for state in self.store.ticket_rounds(REPO).values()}, {("push", 0)})
        self.reruns.assert_not_called()


class BatchRequiredTest(BatchRequiredCase):
    def hold_unresolved(self, *steps):
        self.add_members(2)
        batch = self.green_batch()
        known = self.fail_required(batch, 202, *steps)
        missing = self.fail_required(batch, 203, *steps, name="package")
        run, jobs = self.tracking.workflow_runs["203"], self.job_rows[203]
        gaps = {"unmatched": (None, jobs), "moved": (run | {"head_sha": self.base}, jobs), "empty": (run, []),
                "running": (run | {"status": "in_progress", "conclusion": None}, jobs),
                "cancelled": (run | {"conclusion": "cancelled"}, jobs),
                "stale": (run, [jobs[0] | {"run_attempt": 2}]), "other job": (run, [jobs[0] | {"name": "web"}]),
                "no steps": (run, [jobs[0] | {"steps": []}])}
        for name, (sample, rows) in gaps.items():
            for order in ((known, missing), (missing, known)):
                with self.subTest(gap=name, first=order[0]["name"]):
                    self.tracking.workflow_runs.pop("203", None)
                    if sample:
                        self.tracking.workflow_runs["203"] = sample
                    self.job_rows[203] = rows
                    self.assert_untouched(batch, self.step_required(*order))
        self.tracking.workflow_runs["203"], self.job_rows[203] = run, jobs
        return batch, self.step_required(known, missing)

    def test_confirmed_check_waits_for_every_failed_required_row(self):
        batch, split = self.hold_unresolved()
        self.assertGreater(split["generation"], batch["generation"])
        self.assertEqual((self.issues(split), self.pending(split)), ([2], [[1]]))
        failure = self.store.landing_batch(batch["generation"])["receipts"]["failure"]
        self.assertEqual(failure, {"runs": [[202, 1], [203, 1]], "jobs": ["checks", "package"]})

    def test_setup_failure_waits_for_every_failed_required_row_before_its_one_rerun(self):
        batch, held = self.hold_unresolved(*NO_RUNNER)
        self.assertEqual((held["generation"], held["receipts"]["rerun"]["run"]), (batch["generation"], 202))
        self.reruns.assert_called_once_with(REPO, 202)

    def hold_unlinked(self, *steps):
        self.add_members(2)
        batch = self.green_batch()
        first = self.fail_required(batch, 202, *steps)
        second = self.required_row(202, "checks", job=2022)
        [known] = self.job_rows[202]
        other = known | {"id": 2022}
        unlinked = second | {"link": "/actions/runs/202"}
        gaps = {"missing": ([known], second), "earlier attempt": ([known, known | {"id": 2023}], second),
                "same job twice": ([known, other], first), "no job link": ([known, other], unlinked),
                "repeated job": ([known, other, other], second), "no job ID": ([known, known | {"id": None}], second),
                "passed": ([known, other | {"conclusion": "success"}], second)}
        for name, (jobs, row) in gaps.items():
            for rows in ((first, row), (row, first)):
                with self.subTest(gap=name, first=rows[0]["link"]):
                    self.job_rows[202] = jobs
                    self.assert_untouched(batch, self.step_required(*rows))
        self.job_rows[202] = [known, other]
        return batch, self.step_required(first, second)

    def test_confirmed_check_needs_the_linked_job_of_every_row(self):
        batch, split = self.hold_unlinked()
        self.assertGreater(split["generation"], batch["generation"])
        self.assertEqual((self.issues(split), self.pending(split)), ([2], [[1]]))

    def test_setup_failure_needs_the_linked_job_of_every_row_before_its_one_rerun(self):
        batch, held = self.hold_unlinked(*NO_RUNNER)
        self.assertEqual((held["generation"], held["receipts"]["rerun"]["run"]), (batch["generation"], 202))
        self.reruns.assert_called_once_with(REPO, 202)

    def replace_batch_run(self, *steps):
        self.add_members(2)
        batch = self.green_batch()
        row = self.fail_required(batch, 202, *steps)
        self.tracking.workflow_runs.pop("201")
        self.assert_untouched(batch, self.step_required(row))
        self.tracking.workflow_runs["200"] = self.batch_run(batch, 200)
        self.assert_untouched(batch, self.step_required(row))
        self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=2, conclusion="cancelled")
        found = self.step_required(row)
        self.assertEqual((found["stage"], found["run"]["attempt"], found["receipts"]), ("checking", 2, batch["receipts"]))
        held = self.step_required(row)
        self.assert_untouched(batch, held, stage="checking")
        self.assertEqual(held["blockers"], ["Batch run 201 attempt 2 ended with cancelled."])
        self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=3)
        self.assertEqual(self.step_required(row)["run"]["attempt"], 3)
        self.assertEqual(self.step_required(row)["stage"], "tested")
        return batch, self.step_required(row)

    def test_confirmed_required_check_waits_for_the_current_batch_run(self):
        batch, split = self.replace_batch_run()
        self.assertGreater(split["generation"], batch["generation"])
        self.assertEqual((self.issues(split), self.pending(split)), ([2], [[1]]))

    def test_required_setup_failure_waits_for_the_current_batch_run(self):
        _, held = self.replace_batch_run(*NO_RUNNER)
        self.assertEqual(held["receipts"]["rerun"]["run"], 202)
        self.reruns.assert_called_once_with(REPO, 202)

    def assert_green_rerun_keeps_the_ticket(self, batch):
        held = self.redden(batch, 201)
        self.assert_untouched(batch, held, stage="checking")
        self.assertEqual(self.coders(), [])
        self.step("checking")
        self.assertEqual(self.step("tested")["run"]["attempt"], 2)

    def test_rerun_that_turns_green_while_logs_are_read_returns_no_ticket(self):
        batch, report = self.publish(), self.tracking.ci_errors

        def errors(*args):
            self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=2)
            return report(*args)

        self.tracking.ci_errors = errors
        self.assert_green_rerun_keeps_the_ticket(batch)

    def test_rerun_that_turns_green_during_the_parking_read_returns_no_ticket(self):
        batch, park = self.publish(), landing_tracking.park

        def parking(*args, **compared):
            self.tracking.workflow_runs["201"] = self.batch_run(batch, 201, run_attempt=2)
            return park(*args, **compared)

        with patch("fleet.loop.run.landing_tracking.park", side_effect=parking) as reads:
            self.assert_green_rerun_keeps_the_ticket(batch)
        reads.assert_called_once()

    def test_red_batch_run_waits_for_other_required_checks(self):
        batch = self.publish()
        missing = self.required_row(203, "package")
        for pending, row in ((False, missing), (True, missing | {"bucket": "pending"})):
            self.required.return_value = pending, [row]
            for steps in ((), NO_RUNNER):
                with self.subTest(pending=pending, steps=steps):
                    sample = self.batch_run(batch, 201, conclusion="failure")
                    self.job_rows[201] = [self.job(sample, *steps)]
                    if self.store.landing_batch()["run"] is None:
                        self.tracking.workflow_runs["201"] = sample
                        self.step("checking")
                    self.assert_untouched(batch, self.step(), stage="checking")
        self.required.return_value = False, [self.required_row(201, "checks")]
        self.job_rows[201] = [self.job(sample)]
        self.assertEqual(self.step()["stage"], "returned")

    def test_checkout_failure_without_a_terminal_status_spends_no_rerun(self):
        batch = self.green_batch()
        checkout = {"name": "Run actions/checkout@v7", "conclusion": "failure"}
        for status in ({}, {"status": None}, {"status": "queued"}, {"status": "in_progress"}):
            with self.subTest(status=status):
                self.assert_untouched(batch, self.step_required(self.fail_required(batch, 202, SETUP, checkout | status)))
        held = self.step_required(self.fail_required(batch, 202, SETUP, checkout | {"status": "completed"}))
        self.assertEqual(held["receipts"]["rerun"]["run"], 202)
        self.reruns.assert_called_once_with(REPO, 202)

    def test_red_required_check_is_isolated_before_the_merge(self):
        for state in ("BLOCKED", "CLEAN"):
            with self.subTest(state=state):
                self.assertEqual(self.required_failure(state=state)["stage"], "returned")
                self.assertEqual(self.store.ticket_round(REPO, 1).state, "landing_retry")
                self.assertIsNone(self.step())
                with self.store._connection as db:
                    db.execute("UPDATE tickets SET state = 'push', notes = NULL, failure = NULL WHERE issue = 1")

    def test_required_setup_failure_behind_a_blocked_pull_is_rerun(self):
        held = self.required_failure(*NO_RUNNER)
        self.assertEqual((held["stage"], held["receipts"]["rerun"]["run"]), ("tested", 202))
        self.reruns.assert_called_once_with(REPO, 202)

    def test_required_metadata_failure_behind_a_blocked_pull_records_the_repair(self):
        held = self.required_failure(job={"name": "PR metadata"})
        self.assertEqual((held["stage"], held["receipts"]["metadata_runs"]), ("tested", [202]))
        self.reruns.assert_not_called()

    def test_blocked_pull_without_a_red_check_stays_held(self):
        self.green_batch()
        held = self.step_required(self.required_row(201, "checks", "pass"))
        self.assertEqual((held["stage"], held["blockers"]), ("tested", ["The batch pull is not mergeable."]))
