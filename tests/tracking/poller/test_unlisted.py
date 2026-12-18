import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from fleet.tracking.poller import Poller, Response

from .test_cards import ISSUES, REPOSITORY
from .test_poller import PROJECT, Clock, FakeGitHub

ROOT = "/repos/sample/first/issues"


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class LaggingList(FakeGitHub):
    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.listed = {}

    def publish(self, row, *, changed, listed):
        self.listed[row["number"]] = row | {"updated_at": stamp(changed)}, listed

    def rest(self, path, etag, deadline=None):
        parts = urlsplit(path)
        since = parse_qs(parts.query).get("since")
        if parts.path != ROOT or since is None:
            return super().rest(path, etag, deadline)
        self.rest_calls.append((path, etag))
        rows = [row for row, listed in self.listed.values()
                if listed <= self.clock.now and row["updated_at"] >= since[0]]
        return Response(200, {}, rows)


def blocked(number, blocker, github):
    github.replies[f"{ROOT}/{number}/dependencies/blocked_by?per_page=100&page=1"] = lambda _: Response(200, {}, [{
        "number": blocker, "state": "open", "repository_url": "https://api.github.com/repos/sample/first"}])
    return {"number": number, "node_id": f"issue-{number}", "state": "open", "updated_at": "first",
            "issue_dependencies_summary": {"total_blocked_by": 1}}


class UnlistedIssueTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def issues(self, poller):
        return poller.snapshot(REPOSITORY)["issues"]["data"]

    def test_an_issue_the_list_shows_late_appears_without_a_full_read(self):
        github = LaggingList(self.clock)
        poller = Poller([PROJECT], github, clock=self.clock)
        poller.poll()
        start = self.clock.now
        github.publish({"number": 9, "node_id": "issue-9", "state": "open"}, changed=start + 1, listed=start + 5)
        github.publish({"number": 1, "node_id": "issue-1", "state": "open"}, changed=start + 2, listed=start + 2)
        self.clock.now = start + 3
        poller.poll()
        self.assertEqual(set(self.issues(poller)), {1})
        self.clock.now = start + 6
        poller.poll()
        self.assertEqual(set(self.issues(poller)), {1, 9})
        self.assertEqual(sum(path == ISSUES for path, _ in github.rest_calls), 1)

    def test_both_feeds_overlap_the_previous_poll(self):
        github = LaggingList(self.clock)
        poller = Poller([PROJECT], github, clock=self.clock)
        poller.poll()
        start = self.clock.now
        github.publish({"number": 1, "node_id": "issue-1", "state": "open"}, changed=start + 2, listed=start + 2)
        self.clock.now = start + 3
        poller.poll()
        github.rest_calls.clear()
        self.clock.now = start + 6
        poller.poll()
        windows = {parse_qs(urlsplit(path).query)["since"][0] for path, _ in github.rest_calls if "since=" in path}
        self.assertEqual(len(windows), 2)
        self.assertTrue(all(window <= stamp(start + 3 - 30) for window in windows), windows)

    def test_a_referenced_issue_the_list_lacks_is_read_directly(self):
        github = FakeGitHub()
        github.serve(ISSUES, [blocked(2, 9, github)], '"listed"')
        github.serve(f"{ROOT}/9", {"number": 9, "node_id": "issue-9", "state": "open"}, '"nine"')
        poller = Poller([PROJECT], github, clock=self.clock)
        poller.poll()
        self.assertTrue(poller.snapshot(REPOSITORY)["issue_details"]["data"][2].get("blocked_by_stale"))
        self.clock.now += 3
        poller.poll()
        self.assertEqual(set(self.issues(poller)), {2, 9})
        details = poller.snapshot(REPOSITORY)["issue_details"]["data"]
        self.assertNotIn("blocked_by_stale", details[2])
        self.assertIn(9, details)
        self.assertEqual(poller.status()["rest"]["issue_reads_last_hour"]["by_caller"], {"unlisted": 1})
        self.assertEqual(sum(path == ISSUES for path, _ in github.rest_calls), 1)

    def test_a_referenced_number_that_is_no_open_issue_is_not_read_every_poll(self):
        github = FakeGitHub()
        github.serve(ISSUES, [blocked(2, 9, github), blocked(3, 8, github)], '"listed"')
        github.replies[f"{ROOT}/9"] = lambda _: Response(404, {}, None)
        github.serve(f"{ROOT}/8", {"number": 8, "node_id": "issue-8", "state": "closed"}, '"eight"')
        poller = Poller([PROJECT], github, clock=self.clock)
        for _ in range(4):
            poller.poll()
            self.clock.now += 3
        self.assertEqual(set(self.issues(poller)), {2, 3})
        reads = [path for path, _ in github.rest_calls if path in (f"{ROOT}/9", f"{ROOT}/8")]
        self.assertEqual(sorted(reads), [f"{ROOT}/8", f"{ROOT}/9"])

    def test_the_referenced_read_stops_at_the_budget_and_keeps_the_list(self):
        github = FakeGitHub()
        github.serve(ISSUES, [blocked(2, 9, github)], '"listed"')
        github.serve(f"{ROOT}/9", {"number": 9, "node_id": "issue-9", "state": "open"}, '"nine"')
        poller = Poller([PROJECT], github, clock=self.clock, hourly_limits={"rest": 10})
        poller.poll()
        self.clock.now += 3
        poller.poll()
        sample = poller.snapshot(REPOSITORY)["issues"]
        self.assertEqual((set(sample["data"]), sample["error"]), ({2}, None))
        self.assertNotIn(f"{ROOT}/9", [path for path, _ in github.rest_calls])

    def test_an_open_issue_read_on_demand_joins_the_list(self):
        github = FakeGitHub()
        github.serve(f"{ROOT}/9", {"number": 9, "node_id": "issue-9", "state": "open"}, '"nine"')
        github.serve(f"{ROOT}/8", {"number": 8, "node_id": "issue-8", "state": "closed"}, '"eight"')
        poller = Poller([PROJECT], github, clock=self.clock)
        poller.poll()
        self.assertIsNotNone(poller.issue(REPOSITORY, 9))
        self.assertIsNotNone(poller.issue(REPOSITORY, 8))
        self.clock.now += 3
        poller.poll()
        self.assertEqual(set(self.issues(poller)), {9})
        self.assertEqual(sum(path == ISSUES for path, _ in github.rest_calls), 1)
