import errno
import io
import socket
import unittest
from http.client import HTTPSConnection
from unittest.mock import MagicMock, patch

from fleet.tracking.poller import GitHubTransport
from fleet.tracking.poller.quota import Quota

from .test_poller import Clock

LIMITS = {"rest": 5, "graphql": 50}
READS = (
    ("rest", 1, lambda transport: transport.rest("/repos/a/b/issues", None)),
    ("graphql", 10, lambda transport: transport.graphql("query", {})),
    ("rest", 1, lambda transport: transport.job_log("/repos/a/b/actions/jobs/1/logs")),
    ("rest", 1, lambda transport: transport.artifact("/repos/a/b/actions/artifacts/1/zip")),
)
REDIRECT = (b"HTTP/1.1 302 Found\r\nLocation: https://pipelines.actions.githubusercontent.com/log\r\n"
            b"Content-Length: 0\r\n\r\n")


def errors():
    return (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
            socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided"),
            OSError(errno.ENETUNREACH, "Network is unreachable"))


def at_connect(error):
    def connect(connection):
        raise error
    return connect


def at_send(error):
    def connect(connection):
        connection.sock = MagicMock()
        connection.sock.sendall.side_effect = error
    return connect


def at_status_line(error):
    def connect(connection):
        connection.sock = MagicMock()
        connection.sock.makefile.return_value.readline.side_effect = error
    return connect


class ConnectPhaseTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def attempt(self, name, read):
        quota = Quota(self.clock, LIMITS, 0)
        transport = GitHubTransport("fixture-token")
        with self.assertRaises(OSError) as raised:
            quota.request(name, "reads", lambda: read(transport))
        budget = quota.status()[name]
        self.assertEqual(budget["available"], LIMITS[name] - budget["points_last_hour"])
        return budget["points_last_hour"], raised.exception

    @patch.object(HTTPSConnection, "connect", autospec=True)
    def test_the_same_error_is_refunded_only_when_the_first_connect_fails(self, connect):
        for phase, refunded in ((at_connect, True), (at_send, False), (at_status_line, False)):
            for error in errors():
                for name, points, read in READS:
                    with self.subTest(phase=phase.__name__, error=repr(error), name=name):
                        connect.side_effect = phase(error)
                        charged, raised = self.attempt(name, read)
                        self.assertIs(getattr(raised, "reason", raised), error)
                        self.assertEqual(charged, 0 if refunded else points)

    @patch.object(HTTPSConnection, "connect", autospec=True)
    def test_a_connect_timeout_is_charged(self, connect):
        for name, points, read in READS:
            with self.subTest(name=name):
                connect.side_effect = at_connect(TimeoutError("timed out"))
                self.assertEqual(self.attempt(name, read)[0], points)

    @patch.object(HTTPSConnection, "connect", autospec=True)
    def test_a_refused_redirect_connection_is_charged(self, connect):
        def redirected(connection):
            connection.sock = MagicMock()
            connection.sock.makefile.return_value = io.BytesIO(REDIRECT)

        for error in errors():
            for read in READS[2:]:
                with self.subTest(error=repr(error)):
                    calls = iter((redirected, at_connect(error)))
                    connect.side_effect = lambda connection, calls=calls: next(calls)(connection)
                    charged, raised = self.attempt("rest", read[2])
                    self.assertIs(raised.reason, error)
                    self.assertEqual(charged, 1)
