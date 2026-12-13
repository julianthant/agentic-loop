import inspect
import json
from types import SimpleNamespace
from unittest.mock import patch

from fleet.loop.decide import base_red
from fleet.store import open_project

from .test_landing import LandingCase
from .test_rounds import BRANCH, run

TASK_RUN, BASE_RUN, GREEN_BASE_RUN, GUARD_RUN, RESUMED_RUN = 102, 301, 302, 303, 103
GUARD = ".github/workflows/guard.yml"
MOVED_CI_RUN, MOVED_GUARD_RUN, RERUN = 401, 402, 304
MOVED = "e" * 40


class BaseRedCase(LandingCase):
    def setUp(self):
        super().setUp()
        self.job_rows = {TASK_RUN: [job("checks", "failure"), job("lint", "success")],
                         BASE_RUN: [job("checks", "failure"), job("lint", "success")]}
        self.tracking.jobs = lambda repo, run_id: self.job_rows.get(int(run_id), [])
        self.enterContext(self.required())
        self.tracking.branch_heads["main"] = self.base

    def red_landing(self, *base_runs):
        self.approve()
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI"), *base_runs)
        for _ in range(4):
            self.check()

    def base_run(self, number=BASE_RUN, conclusion="failure", created="2026-12-01T00:00:00Z", sha=None, **fields):
        return run(sha or self.base, branch="main", number=number, conclusion=conclusion, event="push", created_at=created,
                   **{"name": "CI"} | fields)

    def guard_run(self, conclusion="failure", number=GUARD_RUN, created="2026-12-01T00:00:00Z", sha=None):
        return self.base_run(number=number, conclusion=conclusion, created=created, sha=sha, name="Guard", path=GUARD)

    def branch_guard(self, name="guard"):
        self.job_rows[305] = [job(name, "failure")]
        return run(self.remote_sha(), number=305, name="Guard", path=GUARD)

    def required(self, *rows):
        payload = json.dumps([{"bucket": bucket, "name": name, "workflow": workflow, "link": "https://github.test/c"}
                              for name, workflow, bucket in rows]).encode()
        return patch("fleet.github.landing.gh", return_value=SimpleNamespace(returncode=0, stdout=payload, stderr=b""))

    def set_rounds(self, count):
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET ci_rounds = ?", (count,))

    def assert_parked(self, state, count=0):
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds), (state, count))
        self.assertTrue((ticket.blocked or "").startswith(base_red.BASE_WAIT), ticket.blocked)


class BaseRedLandingTest(BaseRedCase):
    def test_failures_already_red_on_the_base_park_the_round_without_counting(self):
        self.red_landing(self.base_run())
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds), ("landing_retry", 0))
        self.assertTrue(ticket.blocked.startswith(base_red.BASE_WAIT))
        self.assertIn(self.base, ticket.blocked)
        self.assertEqual((self.coders(), self.leases()), ([], []))
        result = self.check()
        self.assertEqual((self.coders(), result["decisions"]), ([], []))

    def test_a_failure_green_on_the_base_counts_and_starts_a_coder(self):
        self.job_rows[BASE_RUN] = [job("checks", "success"), job("lint", "success")]
        self.red_landing(self.base_run(conclusion="success"))
        [coder] = self.coders()
        self.assertIn("Landing CI failed", coder["brief"])
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_a_failure_missing_on_the_base_counts(self):
        self.red_landing()
        [coder] = self.coders()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_one_failure_green_on_the_base_counts_even_when_another_is_red_there(self):
        self.job_rows[TASK_RUN] = [job("checks", "failure"), job("lint", "failure")]
        self.red_landing(self.base_run())
        [coder] = self.coders()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_a_parked_round_resumes_once_when_the_base_turns_green(self):
        self.red_landing(self.base_run())
        self.assertEqual(self.coders(), [])
        self.job_rows[GREEN_BASE_RUN] = [job("checks", "success"), job("lint", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN), self.base_run(),
                  self.base_run(number=GREEN_BASE_RUN, conclusion="success", sha=MOVED))
        self.tracking.branch_heads["main"] = MOVED
        for _ in range(4):
            self.check()
        [coder] = self.coders()
        self.assertIn("Landing CI failed", coder["brief"])
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, ticket.blocked), ("coding", 0, None))
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.coders()), 1)

    def test_a_parked_round_waits_while_the_base_stays_red(self):
        self.red_landing(self.base_run())
        for _ in range(3):
            self.check()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, self.coders()), ("landing_retry", 0, []))
        self.assertTrue(ticket.blocked.startswith(base_red.BASE_WAIT))


def job(name, conclusion, status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


class BaseRedIdentityTest(BaseRedCase):
    def test_a_same_named_job_red_only_in_another_base_workflow_does_not_park(self):
        self.job_rows[TASK_RUN] = [job("lint", "failure")]
        self.job_rows[BASE_RUN] = [job("lint", "success")]
        self.job_rows[GUARD_RUN] = [job("lint", "failure")]
        self.red_landing(self.base_run(conclusion="success"), self.guard_run())
        [coder] = self.coders()
        self.assertEqual((self.ticket().ci_rounds, self.ticket().blocked), (1, None))

    def test_a_same_named_job_green_only_in_another_base_workflow_does_not_resume(self):
        self.job_rows[TASK_RUN] = [job("lint", "failure")]
        self.job_rows[BASE_RUN] = [job("lint", "failure")]
        self.red_landing(self.base_run())
        self.assert_parked("landing_retry")
        self.job_rows[GUARD_RUN] = [job("lint", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI"), self.base_run(),
                  self.guard_run(conclusion="success", sha=MOVED))
        self.tracking.branch_heads["main"] = MOVED
        for _ in range(3):
            self.check()
        self.assert_parked("landing_retry")
        self.assertEqual(self.coders(), [])

    def test_a_required_check_matching_several_base_workflows_is_unproven(self):
        self.job_rows[BASE_RUN] = [job("checks", "success"), job("lint", "failure")]
        self.job_rows[GUARD_RUN] = [job("lint", "failure")]
        self.approve()
        self.job_rows[TASK_RUN] = [job("checks", "success"), job("lint", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI", conclusion="success"),
                  self.branch_guard("lint"), self.base_run(), self.guard_run())
        with self.required(("lint", "", "fail")):
            for _ in range(4):
                self.check()
        [coder] = self.coders()
        self.assertEqual((self.ticket().ci_rounds, self.ticket().blocked), (1, None))


class BaseRedRequiredChecksTest(BaseRedCase):
    def test_a_required_check_red_only_on_the_pull_request_counts_with_a_base_red_ci_job(self):
        self.job_rows[GUARD_RUN] = [job("guard", "success")]
        self.approve()
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI"), self.branch_guard(), self.base_run(), self.guard_run(conclusion="success"))
        with self.required(("checks", "CI", "fail"), ("guard", "Guard", "fail")):
            for _ in range(4):
                self.check()
        [coder] = self.coders()
        self.assertEqual((self.ticket().ci_rounds, self.ticket().blocked), (1, None))

    def test_a_required_check_red_on_the_base_parks_with_a_base_red_ci_job(self):
        self.job_rows[GUARD_RUN] = [job("guard", "failure")]
        self.approve()
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI"), self.branch_guard(), self.base_run(), self.guard_run())
        with self.required(("checks", "CI", "fail"), ("guard", "Guard", "fail")):
            for _ in range(4):
                self.check()
        self.assert_parked("landing_retry")
        self.assertEqual(self.coders(), [])

    def test_a_required_check_only_failure_red_on_the_base_parks(self):
        self.job_rows[GUARD_RUN] = [job("guard", "failure")]
        self.approve()
        self.job_rows[TASK_RUN] = [job("checks", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI", conclusion="success"),
                  self.branch_guard(), self.guard_run())
        with self.required(("checks", "CI", "pass"), ("guard", "Guard", "fail")):
            for _ in range(4):
                self.check()
        self.assert_parked("landing_retry")
        self.assertEqual(self.coders(), [])


class BaseRedTaskCiTest(BaseRedCase):
    def resolved_at_two_rounds(self, task_jobs, base_jobs):
        self.conflict()
        self.allow_resolution()
        self.approve()
        head = self.resolve(change_task=True)
        self.assertEqual(self.ticket().state, "ci_pending")
        self.set_rounds(2)
        self.job_rows[TASK_RUN], self.job_rows[BASE_RUN] = task_jobs, base_jobs
        self.runs(run(head, number=TASK_RUN, name="CI"), self.base_run())
        for _ in range(3):
            self.check()
        return head

    def test_task_ci_red_on_the_merged_base_parks_at_two_rounds_and_resumes_into_review(self):
        self.resolved_at_two_rounds([job("checks", "failure")], [job("checks", "failure")])
        self.assert_parked("ci_failed", 2)
        coders = len(self.coders())
        self.job_rows[GREEN_BASE_RUN] = [job("checks", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI"), self.base_run(),
                  self.base_run(number=GREEN_BASE_RUN, conclusion="success", sha=MOVED))
        self.tracking.branch_heads["main"] = MOVED
        for _ in range(3):
            self.check()
        self.assertEqual(len(self.coders()), coders + 1)
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, ticket.blocked), ("coding", 2, None))
        for _ in range(2):
            self.check()
        self.assertEqual(len(self.coders()), coders + 1)
        [coder] = self.leases()
        head = self.commit_file("task.txt", "fixed after base\n")
        self.command("push", "origin", BRANCH)
        self.push(head, owner=(coder.session.dispatch, coder.session.terminal))
        self.runs(run(head, number=RESUMED_RUN, name="CI", conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, head)

    def test_a_mixed_task_ci_failure_counts_and_stops_at_the_limit(self):
        self.resolved_at_two_rounds([job("checks", "failure"), job("lint", "failure")],
                                    [job("checks", "failure"), job("lint", "success")])
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.ci_rounds, ticket.blocked), ("ci_failed", 3, None))


class BaseRedResumeTest(BaseRedCase):
    def park_on_guard_lint(self):
        self.job_rows[BASE_RUN] = [job("checks", "success")]
        self.job_rows[GUARD_RUN] = [job("lint", "failure")]
        self.approve()
        self.job_rows[TASK_RUN] = [job("checks", "success")]
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI", conclusion="success"),
                  self.branch_guard("lint"), self.base_run(conclusion="success"),
                  self.guard_run())
        with self.required(("lint", "", "fail")):
            for _ in range(4):
                self.check()
        self.assert_parked("landing_retry")

    def move_base(self, *runs, head=MOVED):
        self.tracking.branch_heads["main"] = head
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI", conclusion="success"), *runs)
        for _ in range(3):
            self.check()

    def test_a_check_resolved_to_one_base_workflow_resumes_only_when_that_workflow_is_green(self):
        self.park_on_guard_lint()
        self.job_rows[MOVED_CI_RUN] = [job("checks", "success"), job("lint", "success")]
        self.move_base(self.base_run(number=MOVED_CI_RUN, conclusion="success", sha=MOVED))
        self.assert_parked("landing_retry")
        self.assertEqual(self.coders(), [])
        self.job_rows[MOVED_GUARD_RUN] = [job("lint", "success")]
        self.move_base(self.base_run(number=MOVED_CI_RUN, conclusion="success", sha=MOVED),
                       self.guard_run(number=MOVED_GUARD_RUN, conclusion="success", sha=MOVED))
        self.assertEqual(len(self.coders()), 1)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("coding", 0))

    def test_an_older_red_run_does_not_park_while_the_newer_run_is_still_running(self):
        self.job_rows[GREEN_BASE_RUN] = [job("checks", None, "in_progress")]
        self.red_landing(self.base_run(),
                         self.base_run(number=GREEN_BASE_RUN, conclusion=None, status="in_progress",
                                       created="2026-12-02T00:00:00Z"))
        [coder] = self.coders()
        self.assertEqual((self.ticket().ci_rounds, self.ticket().blocked), (1, None))

    def test_an_older_green_run_does_not_resume_while_the_newer_run_is_still_running(self):
        self.red_landing(self.base_run())
        self.assert_parked("landing_retry")
        self.job_rows[GREEN_BASE_RUN] = [job("checks", "success")]
        self.job_rows[RERUN] = [job("checks", None, "queued")]
        green = self.base_run(sha=MOVED, number=GREEN_BASE_RUN, conclusion="success", created="2026-12-02T00:00:00Z")
        rerun = self.base_run(sha=MOVED, number=RERUN, conclusion=None, status="queued", created="2026-12-03T00:00:00Z")
        self.move_base(green, rerun)
        self.assert_parked("landing_retry")
        self.assertEqual(self.coders(), [])

    def test_green_rerun_on_original_base_does_not_resume(self):
        self.red_landing(self.base_run())
        self.job_rows[GREEN_BASE_RUN] = [job("checks", "success")]
        self.move_base(self.base_run(number=GREEN_BASE_RUN, conclusion="success"), head=self.base)
        self.assert_parked("landing_retry")

    def test_duplicate_jobs_never_release_a_hold_in_either_order(self):
        self.red_landing(self.base_run())
        for first, second in (("success", "failure"), ("failure", "success")):
            self.job_rows[MOVED_CI_RUN] = [job("checks", first), job("checks", second)]
            self.move_base(self.base_run(number=MOVED_CI_RUN, sha=MOVED))
            self.assert_parked("landing_retry")
            self.assertEqual(self.coders(), [])


class BaseRedSnapshotTest(BaseRedCase):
    def test_duplicate_failure_last_counts(self):
        self.job_rows[BASE_RUN] = [job("checks", "success"), job("checks", "failure")]
        self.red_landing(self.base_run())
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_duplicate_success_last_counts(self):
        self.job_rows[BASE_RUN] = [job("checks", "failure"), job("checks", "success")]
        self.red_landing(self.base_run())
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_duplicate_branch_jobs_count(self):
        self.job_rows[TASK_RUN] *= 2
        self.red_landing(self.base_run())
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_missing_branch_workflow_cannot_be_inferred_from_base(self):
        self.job_rows[GUARD_RUN] = [job("guard", "failure")]
        with self.required(("guard", "Guard", "fail")):
            self.red_landing(self.base_run(), self.guard_run())
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_newer_pending_branch_workflow_cannot_prove_a_required_failure(self):
        self.approve()
        self.job_rows[GUARD_RUN] = [job("guard", "failure")]
        self.job_rows[306] = [job("guard", None, "queued")]
        self.runs(run(self.remote_sha(), number=TASK_RUN, name="CI"), self.branch_guard(),
                  run(self.remote_sha(), number=306, path=GUARD, name="Guard", status="queued", conclusion=None),
                  self.base_run(), self.guard_run())
        with self.required(("guard", "Guard", "fail")):
            for _ in range(4):
                self.check()
        self.assertEqual(self.ticket().ci_rounds, 1)

    def test_changed_display_name_does_not_change_workflow_identity(self):
        self.red_landing(self.base_run(name="Previous CI"))
        self.assert_parked("landing_retry")

    def test_decisions_do_not_trigger_job_or_required_check_reads(self):
        def reader(result):
            for frame in inspect.stack():
                self.assertNotIn(frame.frame.f_globals.get("__name__"),
                                 (base_red.__name__, "fleet.loop.run.base_wait"))
            return result

        self.tracking.jobs = lambda repo, run_id: reader(self.job_rows.get(int(run_id), []))
        with patch("fleet.github.landing.LandingPulls.required_checks", side_effect=lambda pull: reader((False, []))):
            self.red_landing(self.base_run())
        self.assert_parked("landing_retry")
