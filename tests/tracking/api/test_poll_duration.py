from unittest import TestCase

from fleet.tracking.poller import Response

from . import test_issue_cache


class PollDurationTest(TestCase):
    setUp = test_issue_cache.IssueCacheTest.setUp
    request = test_issue_cache.IssueCacheTest.request

    def test_status_times_each_source_and_keeps_the_last_good_time_on_failure(self):
        rest, graph = self.github.rest, self.github.graphql

        def read(path, tag, deadline=None):
            self.now += 0.25
            return rest(path, tag, deadline)

        def details(query, variables):
            self.now += 1
            return graph(query, variables)

        self.github.rest, self.github.graphql = read, details
        repo = "team/project"
        self.tracking.poller.poll(repo)
        status, body = self.request("/api/status")
        self.assertEqual(status, 200)
        sources = body["sources"][repo]
        self.assertEqual({key: source["duration_seconds"] for key, source in sources.items()}, {
            "issues": 0.5, "pulls": 0.5, "heads": 0.25, "runs": 0.25, "milestones": 0.25,
            "issue_details": 1.5,
        })
        last = sources["heads"]["last_good_at"]

        def fail(path, tag, deadline=None):
            if "/branches?" in path:
                self.now += 2
                return Response(503, {}, None)
            return read(path, tag, deadline)

        self.github.rest = fail
        self.now += 3
        self.tracking.poller.poll(repo)
        head = self.request("/api/status")[1]["sources"][repo]["heads"]
        self.assertEqual(head["duration_seconds"], 2)
        self.assertEqual(head["last_good_at"], last)
        self.assertTrue(head["error"])
