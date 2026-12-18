import unittest

from fleet.tracking.poller import Poller, Response

from .test_cards import ISSUES, REPOSITORY
from .test_poller import PROJECT, Clock, FakeGitHub


class IssueDeltaTest(unittest.TestCase):
    def test_failed_second_page_retries_same_window_and_full_read_repairs_omissions(self):
        clock, github = Clock(), FakeGitHub()
        poller = Poller([PROJECT], github, clock=clock)
        first = {"number": 1, "node_id": "one", "state": "open"}
        second = {"number": 2, "node_id": "two", "state": "open"}
        github.serve(ISSUES, [first, second], '"initial"')
        poller.poll()
        page = "/repos/sample/first/issues?per_page=100&page={}&state=all&since=1970-01-01T02%3A45%3A40Z"
        closed = first | {"state": "closed"}
        pulls = [{"number": i, "pull_request": {}} for i in range(3, 102)]
        github.serve(page.format(1), [closed, *pulls], '"changed"')
        github.replies[page.format(2)] = lambda _: Response(503, {}, None)
        clock.now += 3
        poller.poll()
        failed = poller.snapshot(REPOSITORY)["issues"]
        self.assertIsNotNone(failed["error"])
        self.assertEqual(failed["data"], {1: first, 2: second})
        github.serve(page.format(2), [], '"empty"')
        clock.now += 3
        poller.poll()
        self.assertIn((page.format(1), '"changed"'), github.rest_calls)
        self.assertEqual(poller.snapshot(REPOSITORY)["issues"]["data"], {1: closed, 2: second})
        repaired = second | {"body": "Missed"}
        github.serve(ISSUES, [repaired], '"repaired"')
        clock.now += 3600
        poller.poll()
        self.assertEqual(poller.snapshot(REPOSITORY)["issues"]["data"], {2: repaired})

    def test_not_modified_refreshes_sources_without_counted_calls(self):
        self.github, self.clock = FakeGitHub(), Clock()
        self.poller = Poller([PROJECT], self.github, clock=self.clock)
        self.poller.poll()
        initial = len(self.github.rest_calls)
        self.assertEqual(initial, 8)
        self.assertEqual(self.poller.status()["rest"]["counted_last_hour"], initial)
        self.clock.now += 2
        self.poller.poll()
        self.assertEqual(len(self.github.rest_calls), initial)
        self.clock.now += 1
        self.poller.poll()
        warm = self.poller.status()["rest"]
        self.assertEqual(warm["points_last_hour_by_source"], {
            "issues": 3, "comments": 2, "pulls": 2, "heads": 1, "runs": 1, "milestones": 1,
        })
        self.github.rest_calls.clear()
        self.clock.now += 3
        self.poller.poll()
        self.assertEqual(len(self.github.rest_calls), 7)
        self.assertTrue(all(tag == '"empty"' for _, tag in self.github.rest_calls))
        feeds = [path for path, _ in self.github.rest_calls if "/issues" in path]
        self.assertEqual(len(feeds), 2)
        self.assertTrue(all("since=" in path for path in feeds))
        self.assertTrue(any("/issues?" in path and "state=all" in path for path in feeds))
        self.assertTrue(any("/issues/comments?" in path for path in feeds))
        self.assertEqual(self.github.graph_calls, [])
        status = self.poller.status()
        self.assertEqual(status["rest"]["counted_last_hour"], warm["counted_last_hour"])
        self.assertEqual(status["rest"]["not_modified_last_hour"], warm["not_modified_last_hour"] + 7)
        self.assertEqual(status["graphql"]["points_last_hour_by_source"], {})
        issues = self.poller.snapshot(PROJECT["repository"])["issues"]
        self.assertEqual(issues["data"], {})
        self.assertEqual(issues["last_good_at"], self.clock.now)
        self.assertFalse(issues["stale"])

    def test_first_recovered_point_replays_issue_changes_before_a_due_card_scan(self):
        clock, github = Clock(), FakeGitHub()
        poller = Poller([PROJECT], github, clock=clock, hourly_limits={"rest": 9})
        poller.comments(REPOSITORY, 7)
        clock.now += 60
        poller.poll()
        self.assertEqual(poller.status()["rest"]["available"], 0)
        clock.now += 12
        poller.poll()
        self.assertEqual(poller.snapshot(REPOSITORY)["issues"]["budget"], "rest")
        new = {"number": 8, "state": "open", "node_id": "new"}
        page = "/repos/sample/first/issues?per_page=100&page=1&state=all&since=1970-01-01T02%3A46%3A40Z"
        github.serve(page, [new], '"new"')
        clock.now += 3528
        poller.poll()
        sample = poller.snapshot(REPOSITORY)["issues"]
        self.assertIsNone(sample["error"])
        self.assertEqual(sample["data"], {8: new})

    def test_recovery_repairs_an_issue_missing_from_the_incremental_feed(self):
        clock, github = Clock(), FakeGitHub()
        poller = Poller([PROJECT], github, clock=clock, hourly_limits={"rest": 11})
        for number in range(3):
            poller.comments(REPOSITORY, number + 1)
        clock.now += 60
        poller.poll()
        clock.now += 12
        poller.poll()
        self.assertEqual(poller.snapshot(REPOSITORY)["issues"]["budget"], "rest")
        missed = {"number": 8, "state": "open", "node_id": "missed"}
        github.serve(ISSUES, [missed], '"recovered"')
        clock.now += 3528
        poller.poll()
        self.assertEqual(poller.snapshot(REPOSITORY)["issues"]["data"], {8: missed})
