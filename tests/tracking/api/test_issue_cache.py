from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase

from fleet.tracking.poller import STALE_AFTER, Poller, Response

from . import test_api
from .test_github import FakeGitHub


class IssueCacheTest(TestCase):
    request = test_api.TrackingHTTPTest.request
    url_path = "/api/issues?repo=team/project&number="

    def setUp(self):
        test_api.TrackingHTTPTest.setUp(self)
        self.now = 100
        self.github = FakeGitHub()
        rest = self.github.rest

        def read(path, etag, deadline=None):
            if path.endswith("/issues/7"):
                self.github.rest_calls.append((path, etag))
                return Response(200, {}, {"number": 7, "node_id": "issue", "body": "Updated"})
            return rest(path, etag, deadline)

        self.github.rest = read
        projects = [{"repository": repo, "board": 1} for repo in self.tracking.projects]
        self.tracking.poller = Poller(projects, self.github, clock=lambda: self.now)

    def test_poll_hit_expiry_and_explicit_refresh(self):
        self.tracking.poller.poll("team/project")
        self.github.rest_calls.clear()
        self.github.graph_calls.clear()
        path = self.url_path + "7"
        for _ in range(2):
            self.assertEqual(self.request(path)[1]["data"]["body"], "Open issue")
        self.assertEqual(len(self.github.rest_calls), 1)
        self.assertEqual(self.github.graph_calls, [])
        self.assertEqual(self.request(path + "&fresh=1")[1]["data"]["body"], "Updated")
        calls = list(self.github.rest_calls)
        self.now += 1
        sample = self.request(path)[1]
        self.assertEqual((sample["data"]["body"], sample["age_seconds"]), ("Updated", 1))
        self.assertEqual(self.github.rest_calls, calls)
        self.now += STALE_AFTER
        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}] * 2)

    def test_concurrent_misses_outside_the_poll_share_one_read(self):
        start = Barrier(4, timeout=4)

        def read():
            start.wait()
            return self.request(self.url_path + "9")

        with ThreadPoolExecutor(max_workers=4) as pool:
            readers = [pool.submit(read) for _ in range(4)]
            for reader in readers:
                status, sample = reader.result(timeout=4)
                self.assertEqual((status, sample["data"]["body"]), (200, "Old issue"))
        self.assertEqual(self.github.graph_calls, [{"ids": ["old"]}])
        self.assertEqual(len(self.github.rest_calls), 4)

    def test_failed_refresh_does_not_poison_the_next_read(self):
        path = self.url_path + "9"
        graphql = self.github.graphql
        self.github.graphql = lambda *_: Response(503, {}, {})
        self.assertEqual(self.request(path)[0], 503)
        self.github.graphql = graphql
        self.assertEqual(self.request(path)[0], 200)
        self.assertEqual(self.request(path.replace("team/project", "team/other"))[0], 200)
        self.assertEqual(self.github.graph_calls, [{"ids": ["old"]}] * 2)
