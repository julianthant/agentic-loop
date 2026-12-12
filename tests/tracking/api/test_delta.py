from unittest import TestCase

from fleet.tracking.poller import Response

from . import test_issue_cache


class DiscussionTest(TestCase):
    setUp = test_issue_cache.IssueCacheTest.setUp
    request = test_issue_cache.IssueCacheTest.request

    def test_repository_comments_merge_by_issue_and_id_then_reconcile(self):
        repo = "team/project"
        url = "https://api.github.com/repos/team/project/issues/"
        poller = self.tracking.poller
        poller.poll(repo)
        self.github.rest_calls.clear()
        rest = self.github.rest
        changes = [{"id": 15, "issue_url": url + "7", "body": "Posted"},
                   {"id": 13, "issue_url": url + "8", "body": "Other issue"},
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
        calls = [p for p, _ in self.github.rest_calls if "/comments?" in p]
        self.assertEqual(len(calls), 1)
        self.assertIn("/issues/comments?", calls[0])
        self.assertIn("since=", calls[0])
        self.github.rest = rest
        self.now += 3600
        poller.poll(repo)
        self.assertEqual([c["body"] for c in self.request(path)[1]["data"]["comments"]], ["A comment"])
        self.assertFalse(any("/7/comments?" in p for p, _ in self.github.rest_calls))
