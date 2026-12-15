import errno
import socket
import unittest
from email.message import Message
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from fleet.tracking.poller import GitHubTransport, Poller, Response
from fleet.tracking.poller.quota import BudgetReached, Quota
from fleet.tracking.poller.transport import ATTEMPT

from .test_poller import PROJECT, Clock, FakeGitHub


def refused(error):
    def read():
        ATTEMPT.get().failed(error.reason if isinstance(error, URLError) else error)
        raise error
    return read


def unsent():
    return (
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
    URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")),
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
        for error in unsent() * 3:
            with self.subTest(error=repr(error)), self.assertRaises(type(error)):
                self.quota.request("rest", "issues", refused(error))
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
        quota = Quota(self.clock, {"rest": 5}, 0)
        with self.assertRaises(URLError):
            quota.request("rest", "issues", refused(URLError(TimeoutError("timed out"))))
        self.assertEqual(quota.status()["rest"]["points_last_hour"], 1)
        quota = Quota(self.clock, {"graphql": 20}, 0)
        with self.assertRaises(TimeoutError):
            quota.request("graphql", "issues", failing(TimeoutError()))
        self.assertEqual(quota.status()["graphql"]["points_last_hour"], 10)

    def test_answered_responses_are_charged_as_before(self):
        quota = Quota(self.clock, {"rest": 100, "graphql": 100}, 0)
        quota.request("graphql", "issues", lambda: Response(200, {}, {"data": {"rateLimit": {"cost": 7}}}))
        for status in (304, 403, 200, 429):
            quota.request("rest", f"status_{status}", lambda status=status: Response(status, {}, None))
        status = quota.status()
        self.assertEqual(status["rest"]["points_last_hour_by_source"],
                         {"status_403": 1, "status_429": 1, "status_200": 1})
        self.assertEqual(status["rest"]["not_modified_last_hour"], 1)
        self.assertEqual(status["graphql"]["points_last_hour"], 7)

    @patch("fleet.tracking.poller.transport.build_opener")
    def test_a_refused_download_after_github_answered_a_redirect_is_charged(self, build_opener):
        redirect = MagicMock(code=302)
        redirect.__enter__.return_value = redirect
        redirect.headers = Message()
        redirect.headers["Location"] = "https://pipelines.actions.githubusercontent.com/log"
        for index in range(3):
            with self.subTest(error=repr(unsent()[index])):
                quota = Quota(self.clock, {"rest": 5}, 0)
                transport = GitHubTransport("fixture-token")
                for read in (lambda: transport.job_log("/repos/a/b/actions/jobs/1/logs"),
                             lambda: transport.artifact("/repos/a/b/actions/artifacts/1/zip")):
                    error = unsent()[index]
                    build_opener.return_value.open.side_effect = [redirect, error]
                    with self.assertRaises(type(error)):
                        quota.request("rest", "job_logs", read)
                self.assertEqual(quota.status()["rest"]["points_last_hour"], 2)
                self.assertEqual(quota.status()["rest"]["available"], 3)

    @patch("fleet.tracking.poller.transport.build_opener")
    def test_a_body_read_that_fails_after_github_answered_is_charged(self, build_opener):
        def answer(code, location=None):
            response = MagicMock(code=code)
            response.__enter__.return_value = response
            response.headers = Message()
            if location:
                response.headers["Location"] = location
            down = OSError(errno.ENETDOWN, "Network is down")
            response.read.side_effect = down
            response.read1.side_effect = down
            return response

        log = "https://pipelines.actions.githubusercontent.com/log"
        cases = (
            ("rest", 1, [answer(200)], lambda transport: transport.rest("/repos/a/b/issues", None)),
            ("graphql", 10, [answer(200)], lambda transport: transport.graphql("query", {})),
            ("rest", 1, [answer(200)], lambda transport: transport.job_log("/repos/a/b/actions/jobs/1/logs")),
            ("rest", 1, [answer(404)], lambda transport: transport.artifact("/repos/a/b/actions/artifacts/1/zip")),
            ("rest", 1, [answer(302, log), answer(200)],
             lambda transport: transport.job_log("/repos/a/b/actions/jobs/1/logs")),
            ("rest", 1, [answer(302, log), answer(200)],
             lambda transport: transport.artifact("/repos/a/b/actions/artifacts/1/zip")),
        )
        for index, (name, points, responses, read) in enumerate(cases):
            with self.subTest(case=index):
                build_opener.return_value.open.side_effect = responses
                quota = Quota(self.clock, {"rest": 5, "graphql": 50}, 0)
                transport = GitHubTransport("fixture-token")
                with self.assertRaises(OSError) as raised:
                    quota.request(name, "reads", lambda: read(transport))
                self.assertEqual(raised.exception.errno, errno.ENETDOWN)
                self.assertEqual(quota.status()[name]["points_last_hour"], points)

    def test_a_refused_numbered_issue_read_counts_once_without_points_for_an_hour(self):
        issue = ("loop", "team/project#7")
        with self.assertRaises(URLError):
            self.quota.request("rest", "issue", refused(unsent()[0]), issue=issue)
        rest = self.quota.status()["rest"]
        self.assertEqual(rest["issue_reads_last_hour"], {"by_caller": {"loop": 1}, "by_issue": {"team/project#7": 1}})
        self.assertEqual((rest["points_last_hour"], rest["not_modified_last_hour"]), (0, 0))
        self.assertEqual(rest["counted_last_hour"], 0)
        self.clock.now += 3599
        self.assertEqual(self.quota.status()["rest"]["issue_reads_last_hour"]["by_caller"], {"loop": 1})
        self.clock.now += 1
        self.assertEqual(self.quota.status()["rest"]["issue_reads_last_hour"], {"by_caller": {}, "by_issue": {}})

    def test_unsent_reads_still_respect_an_exhausted_budget(self):
        for _ in range(2):
            self.quota.request("rest", "issues", lambda: Response(200, {}, []))
        with self.assertRaises(BudgetReached):
            self.quota.request("rest", "issues", refused(unsent()[0]))


class OutageRecoveryTest(unittest.TestCase):
    def test_first_poll_after_an_outage_longer_than_the_budget_clears_stale_sources(self):
        clock, github = Clock(), FakeGitHub()
        limit = 20
        poller = Poller([PROJECT], github, clock=clock, hourly_limits={"rest": limit, "graphql": 200}, floor=0)
        repository = PROJECT["repository"]
        attempts = []
        rest, graphql = github.rest, github.graphql

        def offline_rest(path, etag, deadline=None):
            attempts.append(path)
            refused(URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")))()

        def offline_graphql(query, variables):
            attempts.append(query)
            refused(URLError(ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")))()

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
