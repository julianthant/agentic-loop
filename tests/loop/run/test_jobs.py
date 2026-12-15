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

    def test_card_budget_backoff_spans_projects_and_expires_without_holding_landing(self):
        from urllib.error import HTTPError

        from fleet.loop.run.inputs import TrackingClient

        now, calls = 100, []
        jobs = Jobs(lambda: now, wall_clock=lambda: 1000 + now)

        def refused(request, timeout):
            calls.append(request.full_url)
            raise HTTPError(request.full_url, 503, "GitHub graphql polling budget reached, retry_at=1400", {}, None)

        client = TrackingClient("http://tracking.example", opener=refused)
        board, card = ("one", "board", 7), ("two", "card", 8, "coder", 0)
        jobs.submit(board, lambda: client.write_card("one", 7, "status", "Active"))
        jobs.wait(5)
        self.assertEqual(len(calls), 1)
        now += 299
        for key in (board, card):
            self.assertFalse(jobs.submit(key, lambda: None))
            self.assertEqual(jobs.state(key), "waiting")
        self.assertTrue(jobs.submit(("one", "round landing", 7), lambda: None))
        now += 1
        self.assertTrue(jobs.submit(card, lambda: None))
        jobs.wait(5)

    def test_card_failure_backs_off_exponentially_without_holding_unrelated_cards(self):
        now = 0
        jobs = Jobs(lambda: now)
        key = ("one", "card", 7, "coder", 0)
        jobs.submit(key, lambda: 1 / 0)
        jobs.wait(5)
        now += 59
        self.assertFalse(jobs.submit(key, lambda: None))
        self.assertTrue(jobs.submit(("one", "board", 8), lambda: None))
        now += 1
        self.assertTrue(jobs.submit(key, lambda: 1 / 0))
        jobs.wait(5)
        now += 60
        self.assertFalse(jobs.submit(key, lambda: None))
        now += 60
        self.assertTrue(jobs.submit(key, lambda: None))
        jobs.wait(5)
