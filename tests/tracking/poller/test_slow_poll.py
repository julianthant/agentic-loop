from threading import Event, Thread
from unittest import TestCase

from fleet.tracking.poller import Poller, Response, STALE_AFTER

from .test_poller import PROJECT, SECOND, Clock, FakeGitHub


class SlowPollTest(TestCase):
    def setUp(self):
        self.clock, self.github = Clock(), FakeGitHub()
        self.repo = PROJECT["repository"]
        for page in (1, 2):
            rows = [{"number": n, "node_id": str(n), "state": "open",
                     "sub_issues_summary": {"total": 0},
                     "issue_dependencies_summary": {"total_blocked_by": 1}}
                    for n in range(100 * (page - 1) + 1, 100 * page + 1)]
            self.github.serve(f"/repos/{self.repo}/issues?per_page=100&page={page}&state=open"
                              "&sort=created&direction=asc", rows, str(page))

    def test_slow_details_recheck_the_list_before_publication(self):
        poller = Poller([PROJECT], self.github, clock=self.clock)
        rest = self.github.rest
        changes = []

        def slow(path, tag, deadline=None):
            if "/issues/1/dependencies/" in path:
                self.clock.now += 45
            if "/issues?" in path and "since=" in path:
                changes.append(path)
                return Response(200, {}, [{"number": 200, "node_id": "edited", "state": "closed"}])
            return rest(path, tag, deadline)

        self.github.rest = slow
        poller.poll()
        snapshot = poller.snapshot(self.repo)
        self.assertEqual(len(snapshot["issues"]["data"]), 200)
        self.assertEqual(len(snapshot["issue_details"]["data"]), 200)
        self.assertEqual(snapshot["issues"]["data"][200]["state"], "closed")
        self.assertEqual(len(changes), 1)
        self.assertLess(snapshot["issues"]["age_seconds"], STALE_AFTER)
        self.assertFalse(snapshot["issues"]["stale"])
        self.assertEqual(self.github.graph_calls[-1][1]["ids"], ["edited"])

    def test_slow_link_does_not_serialize_other_links_or_other_projects(self):
        third = {"repository": "sample/third", "board": 6}
        poller = Poller([PROJECT, SECOND, third], self.github, clock=self.clock)
        blocked, release, sibling, stop = Event(), Event(), Event(), Event()
        peers = {p["repository"]: Event() for p in (SECOND, third)}
        rest = self.github.rest

        def slow(path, tag, deadline=None):
            if "/issues/1/dependencies/" in path:
                blocked.set()
                release.wait(5)
            elif "/dependencies/" in path and blocked.is_set():
                sibling.set()
            for repo, read in peers.items():
                if path.startswith(f"/repos/{repo}/milestones?") and blocked.wait(5):
                    read.set()
            return rest(path, tag, deadline)

        self.github.rest = slow
        runner = Thread(target=poller.run, args=(stop,), daemon=True)
        runner.start()
        try:
            self.assertTrue(blocked.wait(5))
            for read in peers.values():
                self.assertTrue(read.wait(2))
            self.assertTrue(sibling.wait(2))
        finally:
            stop.set()
            release.set()
            runner.join(5)
        self.assertFalse(runner.is_alive())
        for repo in (*peers, self.repo):
            self.assertFalse(poller.sources(repo)["issues"]["stale"])

    def test_loop_checks_during_repeated_warm_polls_see_all_200_issues(self):
        poller = Poller([PROJECT], self.github, clock=self.clock)
        poller.poll()
        rest = self.github.rest
        checks = []

        def slow(path, tag, deadline=None):
            if "/issues/1/dependencies/" in path:
                self.clock.now += 14
                sample = poller.snapshot(self.repo)["issues"]
                checks.append((sample["age_seconds"], len(sample["data"]), sample["error"]))
            return rest(path, tag, deadline)

        self.github.rest = slow
        for _ in range(4):
            self.clock.now += 3
            poller.invalidate_card(self.repo, 1)
            poller.poll()
        self.assertEqual(checks, [(17, 200, None)] * 4)

    def test_failed_recheck_does_not_renew_the_old_list(self):
        poller = Poller([PROJECT], self.github, clock=self.clock)
        poller.poll()
        before = poller.snapshot(self.repo)["issues"]
        rest = self.github.rest
        self.clock.now += 3

        def slow(path, tag, deadline=None):
            if "/issues/1/dependencies/" in path:
                self.clock.now += 45
            if "/issues?" in path and "since=" in path and self.clock.now > before["last_good_at"] + 30:
                return Response(503, {}, None)
            return rest(path, tag, deadline)

        self.github.rest = slow
        poller.invalidate_card(self.repo, 1)
        poller.poll()
        failed = poller.snapshot(self.repo)["issues"]
        self.assertEqual(failed["last_good_at"], before["last_good_at"])
        self.assertEqual(failed["data"], before["data"])
        self.assertTrue(failed["error"])
        self.assertTrue(failed["stale"])
