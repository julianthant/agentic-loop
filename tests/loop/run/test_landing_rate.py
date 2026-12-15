from types import SimpleNamespace
from unittest import TestCase

from fleet.github.client import GitHub, GitHubError
from fleet.loop.run.landing import decision_reason


class LandingRateTest(TestCase):
    def test_rate_limit_carries_only_reset_time_from_github_to_the_decision(self):
        def refuse(args, payload):
            headers = b"HTTP/2.0 200 OK\r\nX-RateLimit-Reset: 1800000000\r\n\r\n" if "--include" in args else b""
            body = b'{"errors":[{"type":"RATE_LIMITED","message":"API rate limit already exceeded for private"}]}'
            return SimpleNamespace(stdout=headers + body, stderr=b"", returncode=1)

        with self.assertRaises(GitHubError) as caught:
            GitHub(refuse).graphql("query LandingPull {}", {})
        reason = decision_reason(f"GitHubError: {caught.exception}", "landing")
        self.assertEqual(reason, "GitHub GraphQL rate limit reached, resets at 2027-01-15 08:00:00 UTC")
        self.assertEqual(decision_reason("GitHubError: GitHub GraphQL failed: API rate limit already exceeded", "push"),
                         "GitHub GraphQL rate limit reached, reset time unavailable")
        self.assertEqual(decision_reason("GitHubError: GitHub GraphQL failed: private", "push"),
                         "GitHub did not complete a landing request")
