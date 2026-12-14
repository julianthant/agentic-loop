from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.run.inputs import TIMEOUT, TrackingClient, TrackingError
from fleet.tracking.poller import GitHubTransport, Poller, Response

from . import test_issue_cache


class IssueTimeoutTest(TestCase):
    setUp = test_issue_cache.IssueCacheTest.setUp
    request = test_issue_cache.IssueCacheTest.request

    def test_stalled_read_releases_both_callers_and_allows_immediate_replacement(self):
        for suffix in ("", "&fresh=1"):
            with self.subTest(suffix=suffix):
                path = test_issue_cache.IssueCacheTest.url_path + "7" + suffix
                entered, release, finished = Event(), Event(), Event()
                rest = self.github.rest
                attempts = []

                def stalled(target, etag, deadline=None):
                    if target.endswith("/issues/7"):
                        attempts.append(current_thread())
                        if len(attempts) == 1:
                            entered.set()
                            release.wait(5)
                            finished.set()
                            return Response(404, {}, {})
                    return rest(target, etag, deadline)

                with (patch.object(self.github, "rest", stalled),
                      patch("fleet.tracking.poller.ISSUE_READ_SECONDS", 0.5),
                      ThreadPoolExecutor(max_workers=2) as pool):
                    first = pool.submit(self.request, path)
                    try:
                        self.assertTrue(entered.wait(1))
                        second = pool.submit(self.request, path)
                        for reader in (first, second):
                            status, body = reader.result(timeout=1.5)
                            self.assertEqual(status, 504)
                            self.assertIn("issue read timed out", body["error"])
                        self.assertEqual(len(attempts), 1)
                        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
                        self.assertEqual(len(attempts), 2)
                    finally:
                        release.set()
                        self.assertTrue(finished.wait(1))
                    attempts[0].join(timeout=1)
                    self.assertFalse(attempts[0].is_alive())
                    self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")

    def test_warm_poll_can_time_out_on_details_while_fresh_comments_remain_available(self):
        repo = "team/project"
        self.tracking.poller.poll(repo)
        self.now += 4
        client = TrackingClient(self.url)
        release = Event()
        rest = self.github.rest

        def slow(path, etag, deadline=None):
            if path.endswith("/issues/7"):
                release.wait(5)
            return rest(path, etag, deadline)

        with (patch.object(self.github, "rest", slow),
              patch("fleet.tracking.poller.ISSUE_READ_SECONDS", 0.2)):
            try:
                self.assertEqual(client.issue(repo, 7)["body"], "Open issue")
                with self.assertRaisesRegex(TrackingError, "504.*issue details and links"):
                    client.fresh_issue(repo, 7)
                self.assertEqual(client.fresh_comments(repo, 7), [{"id": 12, "body": "A comment"}])
            finally:
                release.set()

    def test_transport_connect_timeout_fits_the_remaining_issue_budget(self):
        with patch("fleet.tracking.poller.transport.build_opener") as build:
            opener = build.return_value
            opener.open.side_effect = OSError("unavailable")
            projects = [{"repository": repo, "board": 1} for repo in self.tracking.projects]
            self.tracking.poller = Poller(projects, GitHubTransport("fixture-token"))
            with patch("fleet.tracking.poller.ISSUE_READ_SECONDS", 1):
                self.assertEqual(self.request(test_issue_cache.IssueCacheTest.url_path + "7")[0], 503)
            self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 1)

    def test_server_deadline_precedes_loop_timeout(self):
        from fleet.tracking.poller import ISSUE_READ_SECONDS

        self.assertLess(ISSUE_READ_SECONDS, TIMEOUT)
