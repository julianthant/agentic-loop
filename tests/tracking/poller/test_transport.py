import io
import json
import unittest
from email.message import Message
from urllib.error import HTTPError
from unittest.mock import patch

from fleet.tracking.poller import GitHubTransport


class GitHubTransportTest(unittest.TestCase):
    @patch("fleet.tracking.poller.transport.build_opener")
    def test_conditional_get_keeps_304_status_and_uses_authentication(self, build_opener):
        opener = build_opener.return_value
        headers = Message()
        headers["X-RateLimit-Remaining"] = "42"
        opener.open.side_effect = HTTPError(
            "https://api.github.com/repos/sample/app/issues", 304, "Not Modified", headers, io.BytesIO(),
        )
        transport = GitHubTransport("fixture-token")

        reply = transport.rest("/repos/sample/app/issues", '"cached"')

        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
        self.assertEqual(request.get_header("If-none-match"), '"cached"')
        self.assertEqual(reply.status, 304)
        self.assertIsNone(reply.data)
        self.assertEqual(reply.headers["x-ratelimit-remaining"], "42")

    @patch("fleet.tracking.poller.transport.build_opener")
    def test_graphql_posts_query_and_variables_as_json(self, build_opener):
        opener = build_opener.return_value
        response = opener.open.return_value
        response.code = 200
        response.headers = Message()
        response.read.return_value = b'{"data":{"rateLimit":{"cost":1}}}'

        reply = GitHubTransport("fixture-token").graphql("query { rateLimit { cost } }", {})

        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://api.github.com/graphql")
        self.assertEqual(json.loads(request.data), {"query": "query { rateLimit { cost } }", "variables": {}})
        self.assertEqual(reply.data, {"data": {"rateLimit": {"cost": 1}}})
