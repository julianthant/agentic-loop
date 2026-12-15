from unittest import TestCase

from fleet.loop.decide import batch_red
from fleet.loop.decide.batch_red import halves

RUN = {"id": 201, "attempt": 1, "head": "a" * 40, "conclusion": "failure"}
SETUP = {"name": "Set up job", "status": "completed", "conclusion": "success"}
TESTS = {"name": "Run tests", "status": "completed", "conclusion": "failure"}


def classify(run, jobs):
    return batch_red.classify(run, jobs, "PR metadata")


def job(*steps, **fields):
    return {"name": "checks", "run_id": 201, "run_attempt": 1, "head_sha": "a" * 40, "status": "completed",
            "conclusion": "failure", "steps": list(steps)} | fields


class ClassifyTest(TestCase):
    def test_a_failed_check_step_confirms_a_red_run(self):
        cancelled = job(SETUP, conclusion="cancelled")
        self.assertEqual(classify(RUN, [job(SETUP, TESTS), cancelled]), "check")
        timed_out = job(SETUP, TESTS | {"conclusion": "cancelled"}, conclusion="timed_out")
        self.assertEqual(classify(RUN, [timed_out]), "check")

    def test_only_a_failed_runner_or_checkout_step_proves_infrastructure(self):
        skipped = TESTS | {"conclusion": "skipped"}
        for name in ("Set up job", "Run actions/checkout@v7", "Run actions/setup-python@v6"):
            with self.subTest(name=name):
                broken = job(SETUP | {"name": name, "conclusion": "failure"}, skipped)
                self.assertEqual(classify(RUN, [broken, job(SETUP, conclusion="cancelled")]), "infrastructure")
                self.assertEqual(classify(RUN, [broken, job(SETUP, TESTS)]), "check")

    def test_missing_stale_cancelled_or_unproven_evidence_is_unclear(self):
        red = job(SETUP, TESTS)
        for change in ({"run_id": 200}, {"run_attempt": 2}, {"head_sha": "b" * 40}, {"status": "in_progress"},
                       {"steps": []}, {"steps": None}, {"conclusion": "cancelled"}, {"steps": [SETUP]},
                       {"steps": [SETUP, SETUP | {"name": "Run npm ci", "conclusion": "failure"}]},
                       {"steps": [SETUP, TESTS | {"conclusion": "cancelled"}]}):
            with self.subTest(change=change):
                self.assertEqual(classify(RUN, [red | change]), "unclear")
        self.assertEqual(classify(RUN, []), "unclear")
        for conclusion in ("cancelled", "stale", "action_required", None):
            with self.subTest(conclusion=conclusion):
                self.assertEqual(classify(RUN | {"conclusion": conclusion}, [red]), "unclear")

    def test_unidentified_steps_never_prove_a_check(self):
        for step in ({}, {"status": "completed", "conclusion": "failure"}, TESTS | {"name": None}, TESTS | {"name": " "},
                     TESTS | {"status": None}):
            for conclusion in ("failure", "timed_out"):
                with self.subTest(step=step, conclusion=conclusion):
                    self.assertEqual(classify(RUN, [job(SETUP, step, conclusion=conclusion)]), "unclear")
        waiting = {"name": "Run tests", "status": "queued", "conclusion": None}
        self.assertEqual(classify(RUN, [job(SETUP, waiting, conclusion="timed_out")]), "unclear")
        self.assertEqual(classify(RUN, [job(SETUP, waiting | {"status": "in_progress"}, conclusion="timed_out")]), "check")

    def test_one_unclear_failed_job_holds_every_other_failure(self):
        unclear = job(SETUP, name="web")
        setup = job(SETUP | {"conclusion": "failure"})
        for other in (job(SETUP, TESTS), setup, job(SETUP, TESTS, name="PR metadata")):
            for missing in (unclear, unclear | {"steps": []}, unclear | {"conclusion": None}, unclear | {"conclusion": "stale"}):
                with self.subTest(other=other, missing=missing):
                    self.assertEqual(classify(RUN, [other, missing]), "unclear")

    def test_infrastructure_needs_a_completed_failed_setup_step(self):
        checkout = {"name": "Run actions/checkout@v7", "conclusion": "failure"}
        self.assertEqual(classify(RUN, [job(SETUP, checkout | {"status": "completed"})]), "infrastructure")
        for status in ({}, {"status": None}, {"status": "queued"}, {"status": "in_progress"}):
            with self.subTest(status=status):
                self.assertEqual(classify(RUN, [job(SETUP, checkout | status)]), "unclear")
                self.assertEqual(classify(RUN, [job(SETUP, checkout | status, TESTS)]), "unclear")

    def test_a_job_without_a_name_never_proves_a_failure(self):
        for name in ("", " \t", None):
            for steps in ((SETUP, TESTS), (SETUP | {"conclusion": "failure"},)):
                with self.subTest(name=name, steps=steps):
                    self.assertEqual(classify(RUN, [job(*steps, name=name)]), "unclear")
                    self.assertEqual(classify(RUN, [job(*steps), job(*steps, name=name)]), "unclear")

    def test_metadata_needs_a_current_failed_validation_step(self):
        metadata = job(SETUP, TESTS, name="PR metadata")
        passed = job(SETUP, name="web", conclusion="success")
        checkout = metadata | {"steps": [SETUP | {"name": "Run actions/checkout@v7", "conclusion": "failure"}]}
        self.assertEqual(classify(RUN, [metadata, passed]), "metadata")
        self.assertEqual(classify(RUN, [checkout, passed]), "infrastructure")
        self.assertEqual(classify(RUN, [metadata, job(SETUP, TESTS)]), "check")
        for jobs in ([metadata | {"run_attempt": 2}], [metadata | {"head_sha": "b" * 40}], [metadata | {"steps": []}],
                     [metadata, passed | {"run_attempt": 2}]):
            with self.subTest(jobs=jobs):
                self.assertEqual(classify(RUN, jobs), "unclear")
        no_runner = job(SETUP | {"conclusion": "failure"}, name="web")
        for other in (no_runner, job(SETUP, name="web", conclusion="cancelled")):
            with self.subTest(other=other):
                self.assertEqual(classify(RUN, [metadata, other]), "metadata")
        self.assertEqual(classify(RUN, [checkout, no_runner]), "infrastructure")
        retried = RUN | {"attempt": 2}
        self.assertEqual(classify(retried, [metadata | {"run_attempt": 2}, passed]), "metadata")


class HalvesTest(TestCase):
    def test_halves_are_ordered_and_never_empty(self):
        self.assertEqual(halves([1, 2]), ([1], [2]))
        self.assertEqual(halves([3, 1, 2]), ([3, 1], [2]))
