import tempfile
import unittest
from pathlib import Path

from fleet.github.checkout import fast_forward
from fleet.loop.run import Loop

from .support import MACHINE, LoopCase, quiet_pull


class Git:
    """Answers git calls from a table keyed by the first argument and records every call."""

    def __init__(self, **answers):
        self.answers = {"rev-parse": (0, "main"), "status": (0, ""), "fetch": (0, ""),
                        "merge": (0, "Updating a..b"), **answers}
        self.calls = []

    def __call__(self, path, *args):
        self.calls.append(args)
        return self.answers[args[0]]


class FastForwardTest(unittest.TestCase):
    def test_a_clean_checkout_on_the_base_fetches_and_fast_forwards(self):
        git = Git()
        self.assertEqual(fast_forward("/p", "main", git), "fast-forwarded")
        self.assertEqual(git.calls[-2:], [("fetch", "origin", "main"), ("merge", "--ff-only", "origin/main")])

    def test_up_to_date_is_reported_as_such(self):
        self.assertEqual(fast_forward("/p", "main", Git(merge=(0, "Already up to date."))), "up to date")

    def test_another_branch_is_skipped_without_fetching(self):
        git = Git(**{"rev-parse": (0, "task/x")})
        self.assertEqual(fast_forward("/p", "main", git), "skipped: on task/x, not main")
        self.assertEqual(len(git.calls), 1)

    def test_local_changes_are_skipped_without_fetching(self):
        git = Git(status=(0, " M file.py"))
        self.assertEqual(fast_forward("/p", "main", git), "skipped: local changes")
        self.assertNotIn("fetch", [call[0] for call in git.calls])

    def test_a_diverged_branch_fails_and_is_left_alone(self):
        state = fast_forward("/p", "main", Git(merge=(128, "fatal: Not possible to fast-forward")))
        self.assertTrue(state.startswith("failed: merge --ff-only"))

    def test_a_failed_fetch_is_reported(self):
        self.assertTrue(fast_forward("/p", "main", Git(fetch=(1, "no network"))).startswith("failed: fetch"))

    def test_a_real_missing_directory_is_skipped_not_raised(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertTrue(fast_forward(Path(folder), "main").startswith("skipped: not a git checkout"))


class LoopPullTest(LoopCase):
    def loop_with(self, pull):
        return Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
                    clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=pull)

    def pulls(self, loop):
        loop.check()
        self.jobs.wait(5)
        return [action for action in loop.check()["actions"] if action["kind"] == "pull"]

    def test_each_check_pulls_the_main_checkout_with_the_base_branch(self):
        calls = []
        loop = self.loop_with(lambda path, branch: calls.append((path, branch)) or "up to date")
        loop.check()
        self.jobs.wait(5)
        self.assertEqual(calls, [(self.project.root, "main")])

    def test_a_skip_is_recorded_in_the_actions(self):
        [action] = self.pulls(self.loop_with(lambda *_: "skipped: local changes"))
        self.assertEqual((action["repository"], action["state"]), (self.project.repository, "skipped: local changes"))

    def test_a_pull_that_raises_does_not_stop_the_check(self):
        def pull(*_):
            raise RuntimeError("boom")
        result = self.loop_with(pull).check()
        self.jobs.wait(5)
        self.assertEqual([action for action in result["actions"] if action["kind"] == "start"][0]["state"], "started")

    def test_a_pull_that_worked_adds_no_action(self):
        self.assertEqual(self.pulls(self.loop_with(quiet_pull)), [])
