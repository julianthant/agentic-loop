from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.escalation import has_ci_reset
from fleet.loop.issue import decision_issue
from fleet.loop.run.inputs import TrackingClient
from fleet.tracking.poller import STALE_AFTER, Response

from . import test_issue_cache


class DiscussionTest(TestCase):
    setUp = test_issue_cache.IssueCacheTest.setUp
    request = test_issue_cache.IssueCacheTest.request

    def test_loop_sees_a_reset_as_soon_as_the_comment_feed_finishes(self):
        repo = "team/project"
        client = TrackingClient(self.url)
        poller = self.tracking.poller
        poller.poll(repo)
        entered, release = Event(), Event()
        rest = self.github.rest
        reset = {"id": 13, "issue_url": "https://api.github.com/repos/team/project/issues/7",
                 "body": "Ruling: Retry\nResets: CI count", "author_association": "OWNER",
                 "created_at": "2026-12-14T19:30:50Z"}

        def posted(path, etag, deadline=None):
            if "/issues/comments?" in path or "/issues/7/comments?" in path:
                return Response(200, {}, [reset])
            if "/pulls?" in path:
                entered.set()
                self.assertTrue(release.wait(5))
            return rest(path, etag, deadline)

        self.github.rest = posted
        self.now += 3
        with ThreadPoolExecutor(max_workers=1) as pool:
            polling = pool.submit(poller.poll, repo)
            try:
                self.assertTrue(entered.wait(2))
                row = decision_issue(client, repo, 7, screen=lambda comments: has_ci_reset(comments, 0))
                self.assertEqual(row["comments"], [reset])
            finally:
                release.set()
            polling.result(timeout=2)

    def test_repository_comments_merge_by_issue_and_id_then_reconcile(self):
        repo = "team/project"
        url = "https://api.github.com/repos/team/project/issues/"
        poller = self.tracking.poller
        poller.poll(repo)
        self.github.rest_calls.clear()
        rest = self.github.rest
        changes = [{"id": 15, "issue_url": url + "7", "body": "Posted"},
                   {"id": 13, "issue_url": url + "9", "body": "Other issue"},
                   {"id": 12, "issue_url": url + "7", "body": "Edited"}]

        def changed(path, etag, deadline=None):
            if "/issues/comments?" in path and "since=" in path:
                self.github.rest_calls.append((path, etag))
                return Response(200, {}, changes)
            return rest(path, etag, deadline)

        self.github.rest = changed
        self.now += 3
        poller.poll(repo)
        path = test_issue_cache.IssueCacheTest.url_path + "7"
        self.assertEqual(self.request(path)[1]["data"]["comments"], [changes[2], changes[0]])
        self.assertEqual(self.request(test_issue_cache.IssueCacheTest.url_path + "9")[1]["data"]["comments"],
                         [changes[1]])
        calls = [p for p, _ in self.github.rest_calls if "/comments?" in p]
        self.assertEqual(len(calls), 1)
        self.assertIn("/issues/comments?", calls[0])
        self.assertIn("since=", calls[0])
        self.github.rest = rest
        self.now += 3600
        poller.poll(repo)
        self.assertEqual([c["body"] for c in self.request(path)[1]["data"]["comments"]], ["A comment"])
        self.assertFalse(any("/7/comments?" in p for p, _ in self.github.rest_calls))

    def test_failed_feed_revalidates_live_then_retries_without_losing_history(self):
        poller = self.tracking.poller
        poller.poll("team/project")
        rest = self.github.rest
        attempts = []

        def feed(path, etag, deadline=None):
            if "/issues/comments?" in path:
                attempts.append(path)
                if len(attempts) == 1:
                    return Response(503, {}, None)
                return Response(200, {}, [{"id": 13, "body": "New",
                                           "issue_url": "https://api.github.com/repos/team/project/issues/7"}])
            if "/7/comments?" in path:
                return Response(200, {}, [{"body": "Live"}])
            return rest(path, etag, deadline)

        self.github.rest = feed
        path = test_issue_cache.IssueCacheTest.url_path + "7"
        for expected in [["Live"], ["A comment", "New"]]:
            self.now += 3
            poller.poll("team/project")
            self.assertEqual([c["body"] for c in self.request(path)[1]["data"]["comments"]], expected)
        self.assertEqual(attempts, [attempts[0]] * 2)

    def test_unlisted_issue_revalidates_comments_when_cache_expires_during_a_live_read(self):
        self.tracking.poller.poll("team/project")
        self.now += STALE_AFTER - 1
        path = test_issue_cache.IssueCacheTest.url_path + "9"
        started, release = Event(), Event()
        rest = self.github.rest

        class JoinedRead(Future):
            def result(self, timeout=None):
                release.set()
                return super().result(timeout)

        def read(path, etag, deadline=None):
            if path.endswith("/issues/9") and not started.is_set():
                started.set()
                if not release.wait(4):
                    raise TimeoutError("second caller never joined or revalidated")
            if "/issues/9/comments?" in path:
                release.set()
                return Response(200, {}, [{"body": "Revalidated"}])
            return rest(path, etag, deadline)

        self.github.rest = read
        with patch("fleet.tracking.poller.Future", JoinedRead), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.request, path)
            try:
                self.assertTrue(started.wait(1))
                self.now += 1
                status, sample = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(sample["data"]["comments"], [{"body": "Revalidated"}])
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2)[1]["data"]["comments"], [])
