from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from fleet.loop.issue import decision_issue
from fleet.loop.run.inputs import TrackingClient
from fleet.tracking.poller import INTERVAL, Response

from . import test_issue_cache


class FreshBudgetTest(TestCase):
    setUp = test_issue_cache.IssueCacheTest.setUp
    request = test_issue_cache.IssueCacheTest.request
    repo = "team/project"
    path = "/api/issues?repo=team/project&number=7&fresh=1"

    def test_concurrent_and_repeated_fresh_reads_share_issue_until_boundary(self):
        started, joined = Event(), Event()
        graph = self.github.graphql

        class SharedRead(Future):
            def result(self, timeout=None):
                joined.set()
                return super().result(timeout)

        def blocked(query, variables):
            started.set()
            self.assertTrue(joined.wait(4))
            return graph(query, variables)

        with (patch("fleet.tracking.poller.Future", SharedRead), patch.object(self.github, "graphql", blocked),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(self.request, self.path)
            self.assertTrue(started.wait(4))
            second = pool.submit(self.request, self.path)
            for reader in (first, second):
                self.assertEqual(reader.result(timeout=5)[1]["data"]["body"], "Updated")
        self.now += INTERVAL - 1
        self.assertEqual(self.request(self.path)[1]["age_seconds"], INTERVAL - 1)
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}])
        self.assertEqual(sum(path.endswith("/issues/7") for path, _ in self.github.rest_calls), 1)
        self.now += 1
        self.assertEqual(self.request(self.path)[1]["age_seconds"], 0)
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}] * 2)

    def test_loop_uses_recent_poll_and_sees_verdict_posted_between_decisions(self):
        client = TrackingClient(self.url)
        self.tracking.poller.poll(self.repo)
        self.github.graph_calls.clear()
        self.assertEqual(decision_issue(client, self.repo, 7)["comments"][0]["body"], "A comment")
        rest = self.github.rest

        def posted(path, etag, deadline=None):
            if "/comments?" in path:
                return Response(200, {}, [{"body": "REVIEW VERDICT: PUSH"}])
            return rest(path, etag, deadline)

        with patch.object(self.github, "rest", posted):
            self.assertEqual(decision_issue(client, self.repo, 7)["comments"], [{"body": "REVIEW VERDICT: PUSH"}])
        self.assertEqual(self.github.graph_calls, [])
        self.now += INTERVAL
        self.assertEqual(decision_issue(client, self.repo, 7)["body"], "Updated")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}])

    def test_loop_sees_board_only_hold_after_unchanged_issue_poll(self):
        client = TrackingClient(self.url)
        self.tracking.poller.poll(self.repo)
        self.assertEqual(decision_issue(client, self.repo, 7)["card"]["stage"]["name"], "Todo")
        self.github.graph_calls.clear()
        self.github.stage = "Needs you"
        self.now += INTERVAL
        self.tracking.poller.poll(self.repo)
        self.assertEqual(self.tracking.poller.snapshot(self.repo)["issues"]["age_seconds"], 0)
        self.assertEqual(self.github.graph_calls, [])
        for _ in range(2):
            self.assertEqual(decision_issue(client, self.repo, 7)["card"]["stage"]["name"], "Needs you")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}])

    def test_new_poll_or_card_revision_separates_fresh_reads(self):
        self.assertEqual(self.request(self.path)[0], 200)
        self.tracking.poller.poll(self.repo)
        self.github.graph_calls.clear()
        self.assertEqual(self.request(self.path)[0], 200)
        self.tracking.poller.invalidate_card(self.repo, 7)
        self.github.stage = "Coding"
        self.assertEqual(self.request(self.path)[1]["data"]["card"]["stage"]["name"], "Coding")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}] * 2)

    def test_status_counts_live_reads_once_by_caller_and_qualified_issue_for_one_hour(self):
        client = TrackingClient(self.url)
        for _ in range(2):
            decision_issue(client, self.repo, 7)
        self.assertEqual(self.request(self.path.replace("team/project", "team/other"))[0], 200)
        self.now += 1
        self.assertEqual(self.request(self.path.split("&fresh")[0])[0], 200)

        def counts():
            return self.request("/api/status")[1]["rest"]["issue_reads_last_hour"]

        self.assertEqual(counts(), {
            "by_caller": {"loop": 1, "fresh": 1, "issues": 1},
            "by_issue": {"team/project#7": 2, "team/other#7": 1},
        })
        self.now += 3599
        self.assertEqual(counts(), {"by_caller": {"issues": 1}, "by_issue": {"team/project#7": 1}})
        self.now += 1
        self.assertEqual(counts(), {"by_caller": {}, "by_issue": {}})

    def test_late_read_cannot_extend_the_window_or_replace_its_successor(self):
        started, release = Event(), Event()
        graph = self.github.graphql

        def delayed(query, variables):
            reply = graph(query, variables)
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(4))
            return reply

        with patch.object(self.github, "graphql", delayed), ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.request, self.path)
            try:
                self.assertTrue(started.wait(1))
                self.now += INTERVAL
                self.github.stage = "Coding"
                self.assertEqual(self.request(self.path)[1]["data"]["card"]["stage"]["name"], "Coding")
            finally:
                release.set()
            self.assertEqual(old.result(timeout=2)[1]["data"]["card"]["stage"]["name"], "Todo")
        self.assertEqual(self.request(self.path)[1]["data"]["card"]["stage"]["name"], "Coding")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}] * 2)

    def test_confirmed_card_write_overlays_the_poll_without_an_issue_query(self):
        self.tracking.poller.poll(self.repo)
        self.github.graph_calls.clear()
        path = self.path.split("&fresh")[0]
        for field, value in (("stage", "Coding"), ("step", "Reading")):
            self.assertEqual(self.request(path.replace("issues", "cards"), {"field": field, "value": value})[0], 200)
        row = self.request(path)[1]["data"]
        self.assertEqual(row["body"], "Open issue")
        self.assertEqual(row["card"]["stage"], {"name": "Coding"})
        self.assertEqual(row["card"]["step"], {"text": "Reading"})
        self.assertEqual(self.github.graph_calls, [])
        self.assertEqual(self.request(self.path)[1]["data"]["body"], "Updated")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}])

    def test_card_work_waits_at_the_floor_but_fresh_decisions_still_read(self):
        from fleet.github.cards import CardWriter
        from fleet.tracking.poller import Poller

        projects = [{"repository": repo, "board": 1} for repo in self.tracking.projects]
        poller = Poller(projects, self.github, clock=lambda: self.now, hourly_limits={"graphql": 30}, floor=20)
        self.tracking.poller = poller
        self.tracking.card_writer = CardWriter(poller.card_field, self.github.graphql)
        poller.poll(self.repo)
        self.github.graph_calls.clear()
        for issue in (7, 9):
            path = f"/api/cards?repo={self.repo}&number={issue}"
            status, body = self.request(path, {"field": "stage", "value": "Coding"})
            self.assertEqual((status, body["budget"], body["retry_at"]), (503, "graphql", 3700))
        self.assertEqual(self.github.graph_calls, [])
        self.assertEqual(self.request(self.path)[0], 200)
        self.assertEqual(decision_issue(TrackingClient(self.url), self.repo, 9)["body"], "Old issue")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}, {"ids": ["old"]}])
        self.now += 3600
        self.assertEqual(poller.card_field("card", "Agent state").status, 200)

    def test_remote_graphql_floor_defers_cards_until_github_reset(self):
        from fleet.tracking.poller.quota import BudgetReached, Quota

        quota = Quota(lambda: self.now, None, 250)
        reply = Response(200, {"x-ratelimit-remaining": "200", "x-ratelimit-reset": "500"},
                         {"data": {"rateLimit": {"cost": 1}}})
        quota.request("graphql", "issue_details", lambda: reply)
        with self.assertRaises(BudgetReached) as caught:
            quota.request("graphql", "card_field", lambda: self.fail("card spent the reserve"))
        self.assertEqual(caught.exception.retry_at, 500)
        self.assertIs(quota.request("graphql", "issue_on_demand", lambda: reply), reply)
        self.now = 500
        self.assertIs(quota.request("graphql", "card_field", lambda: reply), reply)

    def test_rolling_points_distinguish_cold_fresh_card_and_retry_callers(self):
        from urllib.request import urlopen

        from fleet.github.cards import CardWriter

        poller = self.tracking.poller
        self.tracking.card_writer = CardWriter(poller.card_field, self.github.graphql)
        self.assertEqual(self.request(self.path.split("&fresh")[0])[0], 200)
        client = TrackingClient(self.url)
        decision_issue(client, self.repo, 7)
        client.write_card(self.repo, 7, "stage", "Coding")
        attempts = []

        def lose_first_reply(request, timeout):
            attempts.append(request.full_url)
            if len(attempts) == 1:
                raise TimeoutError("lost reply")
            return urlopen(request, timeout=timeout)

        with patch("fleet.loop.run.inputs.sleep"):
            TrackingClient(self.url, opener=lose_first_reply).write_card(self.repo, 7, "stage", "Coding")

        def points():
            return self.request("/api/status")[1]["graphql"]["demand_points_last_hour"]

        self.assertEqual(points(), {
            "issue_on_demand": {"issues": {"cold_restart": 2}, "loop": {"fresh_read": 2, "card_write": 2, "retry": 2}},
            "card_field": {"loop": {"card_write": 1, "retry": 1}},
        })
        self.now += 3600
        self.assertEqual(points(), {})

    def test_rate_limited_mutation_reports_reset_without_replaying_the_write(self):
        from fleet.github.cards import CardWriter
        from fleet.loop.run.inputs import TrackingError

        attempts = []

        def limited(query, variables):
            attempts.append(variables)
            return Response(200, {"x-ratelimit-reset": "1800000000"},
                            {"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]})

        poller = self.tracking.poller
        poller.poll(self.repo)
        self.tracking.card_writer = CardWriter(poller.card_field, limited)
        with self.assertRaisesRegex(TrackingError, "rate limit.*retry_at=1800000000"):
            TrackingClient(self.url).write_card(self.repo, 7, "stage", "Coding")
        self.assertEqual(len(attempts), 1)
