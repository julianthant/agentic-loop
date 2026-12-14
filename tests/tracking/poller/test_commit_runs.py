from unittest import TestCase

from fleet.tracking.poller import Poller
from fleet.tracking.poller.deadline import UNBOUNDED

from .test_poller import PROJECT, Clock, FakeGitHub

REPO = PROJECT["repository"]
SHA = "a" * 40
RUNS = f"/repos/{REPO}/actions/runs?per_page=100&page=1"
FILTERED = RUNS + "&head_sha=" + SHA
DONE = {"id": 1, "head_sha": SHA, "status": "completed", "conclusion": "failure", "run_attempt": 1}


class CommitRunsTest(TestCase):
    def test_empty_and_active_sets_expire_but_final_conclusions_survive_until_a_rerun(self):
        clock, github = Clock(), FakeGitHub()
        poller = Poller([PROJECT], github, clock=clock)

        def read():
            sample = poller.commit_runs(REPO, SHA, UNBOUNDED)
            self.assertFalse(sample["stale"])
            self.assertIsNone(sample["error"])
            return sample["data"]

        self.assertEqual(read(), {})
        self.assertEqual(read(), {})
        self.assertEqual(len(github.rest_calls), 1)
        active = DONE | {"status": "in_progress", "conclusion": None}
        github.serve(FILTERED, {"workflow_runs": [active]}, '"busy"')
        clock.now += 3
        self.assertEqual(read(), {1: active})
        self.assertEqual(read(), {1: active})
        self.assertEqual(len(github.rest_calls), 2)
        github.serve(FILTERED, {"workflow_runs": [DONE]}, '"done"')
        clock.now += 3
        self.assertEqual(read(), {1: DONE})
        clock.now += 3600
        self.assertEqual(read(), {1: DONE})
        self.assertEqual(len(github.rest_calls), 3)

        rerun = DONE | {"run_attempt": 2, "conclusion": "success"}
        for path in (RUNS, FILTERED):
            github.serve(path, {"workflow_runs": [rerun]}, '"rerun"')
        poller.poll()
        self.assertEqual(read(), {1: rerun})
