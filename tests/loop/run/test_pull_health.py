import unittest

from fleet.github.checkout import PullResult
from fleet.loop.run import Loop
from fleet.loop.run.pull_health import blocked_checkouts, next_record, pull_key
from fleet.store import execution, open_project

from .support import MACHINE, REPO, LoopCase

SKIPPED = PullResult("skipped: local changes", behind=True, changed=3)


def record(**fields):
    return {"checked_at": 5, "repository": REPO, "branch": "main", "state": SKIPPED.state, "changed": 3,
            "blocked": 1} | fields


class PullRecordTest(unittest.TestCase):
    def test_a_first_blocked_pull_starts_a_streak_of_one(self):
        self.assertEqual(next_record(None, REPO, "main", SKIPPED, 5), record())

    def test_each_further_skip_or_failure_extends_the_streak(self):
        failed = PullResult("failed: fetch: offline")
        self.assertEqual(next_record(record(), REPO, "main", failed, 6),
                         record(checked_at=6, state=failed.state, changed=0, blocked=2))

    def test_a_successful_pull_clears_the_streak_once(self):
        cleared = next_record(record(blocked=2), REPO, "main", PullResult("fast-forwarded"), 7)
        self.assertEqual(cleared, record(checked_at=7, state="fast-forwarded", changed=0, blocked=0))
        self.assertIsNone(next_record(cleared, REPO, "main", PullResult("up to date"), 8))
        self.assertIsNone(next_record(None, REPO, "main", PullResult("up to date"), 8))


class BlockedCheckoutsTest(unittest.TestCase):
    def test_two_blocked_pulls_in_a_row_name_the_checkout_and_its_changed_files(self):
        records = {pull_key(REPO): record(blocked=2), pull_key("example-org/other"): record(blocked=1)}
        self.assertEqual(blocked_checkouts(records, [REPO, "example-org/other"]),
                         [{"repository": REPO, "branch": "main", "reason": "3 changed files", "blocked": 2}])

    def test_a_failure_names_the_step_without_the_git_output(self):
        records = {pull_key(REPO): record(state="failed: fetch: fatal: could not read from remote", changed=0,
                                          blocked=4)}
        [row] = blocked_checkouts(records, [REPO])
        self.assertEqual(row["reason"], "failed: fetch")

    def test_an_off_base_skip_names_the_branch(self):
        [row] = blocked_checkouts({pull_key(REPO): record(state="skipped: on task/x, not main", blocked=2)}, [REPO])
        self.assertEqual(row["reason"], "skipped: on task/x, not main")

    def test_a_checkout_that_is_no_longer_served_is_left_out(self):
        self.assertEqual(blocked_checkouts({pull_key(REPO): record(blocked=2)}, ["example-org/other"]), [])


class LoopPullHealthTest(LoopCase):
    def loop_with(self, pull):
        return Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE, run="run_fleet",
                    clock=self.clock, jobs=self.jobs, log=self.logs.append, read_usage=self.read_usage, pull=pull)

    def checked(self, loop):
        loop.check()
        self.jobs.wait(5)
        return self.accounts.check_state(pull_key(REPO))["result"]

    def test_a_stopped_project_still_pulls_its_checkout(self):
        with open_project(self.project.database) as store:
            execution.update(store, execution.state(store)[0], "stopped", [])
        calls = []
        self.checked(self.loop_with(lambda path, branch: calls.append((path, branch)) or PullResult("up to date")))
        self.assertEqual(calls, [(self.project.root, "main")])

    def test_blocked_pulls_are_counted_until_a_pull_succeeds(self):
        outcomes = iter([SKIPPED, SKIPPED, PullResult("fast-forwarded"), PullResult("up to date")])
        loop = self.loop_with(lambda *_: next(outcomes))
        self.assertEqual(self.checked(loop)["blocked"], 1)
        second = self.checked(loop)
        self.assertEqual((second["blocked"], second["changed"], second["state"]), (2, 3, SKIPPED.state))
        self.assertEqual(self.checked(loop)["blocked"], 0)
        self.assertEqual(self.checked(loop)["state"], "fast-forwarded")
