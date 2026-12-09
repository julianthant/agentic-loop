import unittest
from threading import Event

from fleet.loop.run.jobs import Jobs


class JobsJoinTest(unittest.TestCase):
    def test_join_returns_once_the_job_has_finished(self):
        jobs, finished = Jobs(), Event()
        jobs.submit(("mail",), finished.set)
        jobs.join(("mail",), 5)
        self.assertTrue(finished.is_set())
        self.assertEqual(jobs.state(("mail",)), "idle")

    def test_join_gives_up_at_the_timeout_and_leaves_the_job_running(self):
        jobs, release = Jobs(), Event()
        self.addCleanup(jobs.wait, 5)
        self.addCleanup(release.set)
        jobs.submit(("mail",), lambda: release.wait(5))
        jobs.join(("mail",), 0.05)
        self.assertEqual(jobs.state(("mail",)), "running")

    def test_join_of_an_unknown_job_returns_at_once(self):
        Jobs().join(("mail",), 5)

    def test_join_waits_only_for_the_named_job(self):
        jobs, release = Jobs(), Event()
        self.addCleanup(jobs.wait, 5)
        self.addCleanup(release.set)
        jobs.submit(("other",), lambda: release.wait(5))
        jobs.submit(("mail",), lambda: None)
        jobs.join(("mail",), 5)
        self.assertEqual(jobs.state(("mail",)), "idle")
        self.assertEqual(jobs.state(("other",)), "running")
