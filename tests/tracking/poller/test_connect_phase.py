import errno
import socket
import unittest
from http.client import HTTPSConnection
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from fleet.tracking.poller import GitHubTransport
from fleet.tracking.poller.quota import Quota

from .test_poller import Clock

READS = (
    ("rest", 1, lambda transport: transport.rest("/repos/a/b/issues", None)),
    ("graphql", 10, lambda transport: transport.graphql("query", {})),
    ("rest", 1, lambda transport: transport.job_log("/repos/a/b/actions/jobs/1/logs")),
    ("rest", 1, lambda transport: transport.artifact("/repos/a/b/actions/artifacts/1/zip")),
)


def connected_then(error, socks):
    def connect(connection):
        sock = MagicMock()
        sock.makefile.return_value.readline.side_effect = error
        connection.sock = sock
        socks.append(sock)
    return connect


class ConnectPhaseTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def read(self, name, read):
        quota = Quota(self.clock, {"rest": 5, "graphql": 50}, 0)
        transport = GitHubTransport("fixture-token")
        with self.assertRaises(OSError) as raised:
            quota.request(name, "reads", lambda: read(transport))
        return quota.status()[name]["points_last_hour"], raised.exception

    @patch.object(HTTPSConnection, "connect", autospec=True)
    def test_failures_while_connecting_to_github_spend_nothing(self, connect):
        for error in (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
                      socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided"),
                      OSError(errno.ENETUNREACH, "Network is unreachable")):
            for name, _, read in READS:
                with self.subTest(error=repr(error), name=name):
                    connect.side_effect = error
                    points, raised = self.read(name, read)
                    self.assertIsInstance(raised, URLError)
                    self.assertEqual(points, 0)

    @patch.object(HTTPSConnection, "connect", autospec=True)
    def test_a_connect_timeout_is_charged(self, connect):
        connect.side_effect = TimeoutError("timed out")
        for name, points, read in READS:
            with self.subTest(name=name):
                self.assertEqual(self.read(name, read)[0], points)

    @patch.object(HTTPSConnection, "connect", autospec=True)
    def test_a_failure_reading_the_status_line_after_sending_is_charged(self, connect):
        for error in (OSError(errno.ENETDOWN, "Network is down"),
                      ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")):
            socks = []
            connect.side_effect = connected_then(error, socks)
            for name, points, read in READS:
                with self.subTest(error=repr(error), name=name):
                    charged, raised = self.read(name, read)
                    self.assertIs(raised, error)
                    self.assertEqual(charged, points)
                    self.assertTrue(socks[-1].sendall.called)
