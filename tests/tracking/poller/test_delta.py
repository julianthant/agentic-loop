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
        page = "/repos/sample/first/issues?per_page=100&page={}&state=all&since=1970-01-01T02%3A46%3A39Z"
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
