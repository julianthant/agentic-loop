import errno
import socket
import unittest
from urllib.error import URLError

from fleet.tracking.poller import Poller, Response
from fleet.tracking.poller.quota import BudgetReached, Quota

from .test_poller import PROJECT, Clock, FakeGitHub

UNSENT = (
    URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")),
    URLError(socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")),
    URLError(OSError(errno.ENETUNREACH, "Network is unreachable")),
    URLError(OSError(errno.EHOSTUNREACH, "No route to host")),
    ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
)
SENT = (
    TimeoutError("The read operation timed out"),
    URLError(TimeoutError("timed out")),
    ConnectionResetError(errno.ECONNRESET, "Connection reset by peer"),
)


def failing(error):
    def read():
        raise error
    return read


class QuotaFailureTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.quota = Quota(self.clock, {"rest": 2, "graphql": 20}, 0)

    def test_reads_that_never_connect_add_no_points_and_return_their_reserve(self):
        for error in UNSENT * 3:
            with self.subTest(error=repr(error)), self.assertRaises(type(error)):
                self.quota.request("rest", "issues", failing(error))
        rest = self.quota.status()["rest"]
        self.assertEqual((rest["points_last_hour"], rest["counted_last_hour"]), (0, 0))
        self.assertEqual(rest["available"], 2)
        self.assertIsNone(rest["retry_at"])
        reply = Response(200, {}, [])
        self.assertIs(self.quota.request("rest", "issues", lambda: reply), reply)

    def test_reads_that_may_have_been_sent_are_charged_their_reserve(self):
        for error in SENT:
            with self.subTest(error=repr(error)):
                quota = Quota(self.clock, {"rest": 5}, 0)
                with self.assertRaises(type(error)):
                    quota.request("rest", "issues", failing(error))
                self.assertEqual(quota.status()["rest"]["points_last_hour"], 1)
                self.assertEqual(quota.status()["rest"]["available"], 4)
        quota = Quota(self.clock, {"graphql": 20}, 0)
        with self.assertRaises(TimeoutError):
            quota.request("graphql", "issues", failing(TimeoutError()))
        self.assertEqual(quota.status()["graphql"]["points_last_hour"], 10)

    def test_answered_responses_are_charged_as_before(self):
        quota = Quota(self.clock, {"rest": 100, "graphql": 100}, 0)
        for status, points in ((304, 0), (403, 1), (429, 1), (200, 1)):
            quota.request("rest", f"status_{status}", lambda status=status: Response(status, {}, None))
        quota.request("graphql", "issues", lambda: Response(200, {}, {"data": {"rateLimit": {"cost": 7}}}))
        status = quota.status()
        self.assertEqual(status["rest"]["points_last_hour_by_source"],
                         {"status_403": 1, "status_429": 1, "status_200": 1})
        self.assertEqual(status["rest"]["not_modified_last_hour"], 1)
        self.assertEqual(status["graphql"]["points_last_hour"], 7)

    def test_unsent_reads_still_respect_an_exhausted_budget(self):
        for _ in range(2):
            self.quota.request("rest", "issues", lambda: Response(200, {}, []))
        with self.assertRaises(BudgetReached):
            self.quota.request("rest", "issues", failing(UNSENT[0]))


class OutageRecoveryTest(unittest.TestCase):
    def test_first_poll_after_an_outage_longer_than_the_budget_clears_stale_sources(self):
        clock, github = Clock(), FakeGitHub()
        limit = 20
        poller = Poller([PROJECT], github, clock=clock, hourly_limits={"rest": limit, "graphql": 200}, floor=0)
        repository = PROJECT["repository"]
        refused = URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"))
        attempts = []
        rest, graphql = github.rest, github.graphql

        def offline_rest(path, etag, deadline=None):
            attempts.append(path)
            raise refused

        def offline_graphql(query, variables):
            attempts.append(query)
            raise refused

        github.rest, github.graphql = offline_rest, offline_graphql
        for _ in range(50):
            poller.poll()
            clock.now += 60
        self.assertGreater(len(attempts), limit * 2)
        stale = poller.snapshot(repository)
        self.assertTrue(any(source.get("stale") for source in stale.values() if isinstance(source, dict)))
        self.assertEqual(poller.status()["rest"]["points_last_hour"], 0)

        github.rest, github.graphql = rest, graphql
        clock.now = max(clock.now, poller.status()["next_poll_at"][repository])
        poller.poll()
        snapshot = poller.snapshot(repository)
        sources = {name: source for name, source in snapshot.items() if isinstance(source, dict) and "stale" in source}
        self.assertTrue(sources)
        for name, source in sources.items():
            with self.subTest(source=name):
                self.assertIsNone(source["error"])
                self.assertFalse(source["stale"])
