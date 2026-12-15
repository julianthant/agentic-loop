from unittest import TestCase

from fleet.tracking.poller import Poller
from fleet.tracking.poller.deadline import UNBOUNDED

from .test_commit_runs import DONE, FILTERED, REPO, RUNS, SHA
from .test_poller import PROJECT, Clock, FakeGitHub

GREEN = DONE | {"run_attempt": 2, "conclusion": "success"}


class RunObservationsTest(TestCase):
    def setUp(self):
        self.clock, self.github = Clock(), FakeGitHub()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)
        self.github.serve(FILTERED, {"workflow_runs": [DONE]}, '"red"')

    def read(self, **options):
        sample = self.poller.commit_runs(REPO, SHA, UNBOUNDED, **options)
        self.assertIsNone(sample["error"])
        return sample["data"]

    def test_a_newer_contradictory_poll_ends_reuse_inside_the_interval(self):
        self.assertEqual(self.read(), {1: DONE})
        self.github.serve(FILTERED, {"workflow_runs": [GREEN]}, '"green"')
        self.clock.now += 1
        self.assertEqual(self.read(), {1: DONE})
        self.github.serve(RUNS, {"workflow_runs": [GREEN]}, '"feed"')
        self.poller.poll()
        self.assertEqual(self.read(), {1: GREEN})

    def test_a_refresh_reads_github_inside_the_interval(self):
        self.assertEqual(self.read(), {1: DONE})
        self.github.serve(FILTERED, {"workflow_runs": [GREEN]}, '"green"')
        self.assertEqual(self.read(), {1: DONE})
        self.assertEqual(self.read(refresh=True), {1: GREEN})
        self.assertEqual(self.read(), {1: GREEN})
