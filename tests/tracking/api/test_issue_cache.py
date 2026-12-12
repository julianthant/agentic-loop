from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.cli.release import Release
from fleet.loop.run.inputs import TrackingClient
from fleet.tracking.poller import STALE_AFTER, Poller, Response

from . import test_api
from .test_github import FakeGitHub


class IssueCacheTest(TestCase):
    request = test_api.TrackingHTTPTest.request
    url_path = "/api/issues?repo=team/project&number="

    def setUp(self):
        test_api.TrackingHTTPTest.setUp(self)
        self.now = 100
        self.github = FakeGitHub()
        rest = self.github.rest

        def read(path, etag, deadline=None):
            if path.endswith("/issues/7"):
                self.github.rest_calls.append((path, etag))
                return Response(200, {}, {"number": 7, "node_id": "issue", "body": "Updated"})
            return rest(path, etag, deadline)

        self.github.rest = read
        projects = [{"repository": repo, "board": 1} for repo in self.tracking.projects]
        self.tracking.poller = Poller(projects, self.github, clock=lambda: self.now)

    def test_poll_hit_expiry_and_explicit_refresh(self):
        self.tracking.poller.poll("team/project")
        self.github.rest_calls.clear()
        self.github.graph_calls.clear()
        path = self.url_path + "7"
        before = self.tracking.poller.status()["rest"]["counted_last_hour"]
        for _ in range(2):
            self.assertEqual(self.request(path)[1]["data"]["body"], "Open issue")
        self.assertEqual(self.tracking.poller.status()["rest"]["counted_last_hour"], before + 1)
        self.assertEqual(len(self.github.rest_calls), 2)
        self.assertTrue(all("/comments?" in path for path, _ in self.github.rest_calls))
        self.assertEqual(self.github.graph_calls, [])
        self.assertEqual(self.request(path + "&fresh=1")[1]["data"]["body"], "Updated")
        calls = len(self.github.rest_calls)
        self.now += 1
        sample = self.request(path)[1]
        self.assertEqual((sample["data"]["body"], sample["age_seconds"]), ("Open issue", 1))
        self.assertEqual(len(self.github.rest_calls), calls + 1)
        self.now += STALE_AFTER
        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
        self.assertEqual(self.github.graph_calls, [{"ids": ["issue"]}] * 2)

    def test_partial_poll_failure_keeps_healthy_details_usable(self):
        repo = "team/project"
        poller = self.tracking.poller
        poller.poll(repo)
        rest, graph = self.github.rest, self.github.graphql

        def rows(path, etag, deadline=None):
            if "/issues?" in path:
                return Response(200, {}, [{"number": 7, "node_id": "issue", "body": "Current"},
                                          {"number": 9, "node_id": "broken"}])
            return rest(path, etag, deadline)

        def partial(query, variables):
            reply = graph(query, variables)
            if "broken" in variables["ids"]:
                reply.data["data"]["nodes"][variables["ids"].index("broken")] = None
            return reply

        self.github.rest, self.github.graphql = rows, partial
        for _ in range(2):
            self.now += STALE_AFTER
            poller.poll(repo)
            self.assertTrue(poller.snapshot(repo)["issue_details"]["stale"])
            with patch.object(self.github, "graphql", return_value=Response(503, {}, {})) as demand:
                status, response = self.request(self.url_path + "7")
                self.assertEqual(status, 200)
                self.assertEqual(response["data"]["body"], "Current")
                demand.assert_not_called()
                self.assertEqual(self.request(self.url_path + "9")[0], 503)

    def test_incomplete_details_require_live_reads_even_for_an_unchanged_row(self):
        repo = "team/project"
        path = self.url_path + "7"
        poller = self.tracking.poller
        poller.poll(repo)
        self.assertEqual(self.request(path + "&fresh=1")[0], 200)
        rest = self.github.rest

        def edited(path, etag, deadline=None):
            if "/issues?" in path:
                return Response(200, {}, [{"number": 7, "node_id": "issue", "body": "Edited"}])
            return rest(path, etag, deadline)

        self.now += 4
        with (patch.object(self.github, "rest", edited),
              patch.object(self.github, "graphql", return_value=Response(503, {}, {}))):
            poller.poll(repo)
            sources = poller.snapshot(repo)
            self.assertEqual(sources["issues"]["data"][7]["body"], "Edited")
            self.assertNotIn(7, sources["issue_details"]["data"])
            self.assertEqual(self.request(path)[0], 503)

        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
        self.now += 15
        with (patch.object(self.github, "rest", edited),
              patch.object(self.github, "graphql", return_value=Response(503, {}, {}))):
            poller.poll(repo)
            self.assertEqual(poller.snapshot(repo)["issues"]["data"][7]["body"], "Edited")
            self.assertEqual(self.request(path)[0], 503)

    def test_a_card_change_after_the_rest_read_waits_for_the_next_poll(self):
        repo = "team/project"
        path = self.url_path + "7"
        poller = self.tracking.poller
        started, release = Event(), Event()
        rest = self.github.rest

        def paused(path, etag, deadline=None):
            if "/pulls?" in path and not started.is_set():
                started.set()
                if not release.wait(4):
                    raise TimeoutError("card was not invalidated")
            return rest(path, etag, deadline)

        with patch.object(self.github, "rest", paused), ThreadPoolExecutor(max_workers=1) as pool:
            polling = pool.submit(poller.poll, repo)
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
                poller.invalidate_card(repo, 7)
            finally:
                release.set()
            polling.result(timeout=2)
        self.assertEqual(poller.snapshot(repo)["issues"]["data"][7]["body"], "Open issue")
        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")

    def test_a_new_card_revision_cannot_join_a_pre_write_read(self):
        repo = "team/project"
        path = self.url_path + "7"
        poller = self.tracking.poller
        poller.poll(repo)
        poller.invalidate_card(repo, 7)
        started, release = Event(), Event()
        graphql = self.github.graphql

        def blocked(query, variables):
            if started.is_set():
                return Response(503, {}, {})
            started.set()
            if not release.wait(4):
                raise TimeoutError("poll did not finish")
            return graphql(query, variables)

        self.github.graphql = blocked
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.request, path)
            try:
                self.assertTrue(started.wait(1))
                poller.invalidate_card(repo, 7)
                self.now += 4
                poller.poll(repo)
                self.assertEqual(self.request(path)[0], 503)
            finally:
                release.set()
            self.assertEqual(old.result(timeout=2)[0], 200)
        self.assertEqual(self.request(path)[0], 503)

    def test_live_404_is_returned_and_never_retained(self):
        path = self.url_path + "7"
        with patch.object(self.github, "rest", return_value=Response(404, {}, {})) as rest:
            self.assertEqual(self.request(path)[0], 404)
            rest.assert_called_once()
        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
        self.tracking.poller.poll("team/project")
        with patch.object(self.github, "rest", return_value=Response(404, {}, {})) as rest:
            self.assertEqual(self.request(path + "&fresh=1")[0], 404)
            rest.assert_called_once()
        self.assertEqual(self.request(path)[1]["data"]["body"], "Open issue")

    def test_pending_card_revision_forces_live_until_recovery(self):
        repo = "team/project"
        poller = self.tracking.poller
        rest = self.github.rest

        def rows(path, etag, deadline=None):
            if "/issues?" in path:
                return Response(200, {}, [{"number": 7, "node_id": "issue"}, {"number": 9, "node_id": "old"}])
            return rest(path, etag, deadline)

        self.github.rest = rows
        poller.poll(repo)
        path = self.url_path + "7"
        self.assertEqual(self.request(path + "&fresh=1")[1]["data"]["card"]["stage"]["name"], "Todo")
        self.github.stage = "Coding"
        poller.invalidate_card(repo, 7)
        self.now += 4
        with patch.object(self.github, "graphql", return_value=Response(503, {}, {})) as graph:
            poller.poll(repo)
            self.assertEqual(graph.call_count, 1)
            self.assertEqual(self.request(self.url_path + "9")[0], 200)
            self.assertEqual(graph.call_count, 1)
            self.assertEqual(self.request(path)[0], 503)
            self.assertEqual(graph.call_count, 2)
        self.assertEqual(self.request(path)[1]["data"]["body"], "Updated")
        self.now += 15
        poller.poll(repo)
        with patch.object(self.github, "graphql", return_value=Response(503, {}, {})) as graph:
            self.assertEqual(self.request(path)[1]["data"]["card"]["stage"]["name"], "Coding")
            graph.assert_not_called()

    def test_edited_issue_with_incomplete_details_cannot_join_an_older_read(self):
        self.assert_new_read_after_poll(removed=False)

    def test_removed_issue_cannot_join_an_older_read(self):
        self.assert_new_read_after_poll(removed=True)

    def assert_new_read_after_poll(self, *, removed):
        repo = "team/project"
        path = self.url_path + "7"
        poller = self.tracking.poller
        poller.poll(repo)
        self.now += STALE_AFTER
        started, release = Event(), Event()
        rest, graphql = self.github.rest, self.github.graphql
        edited = {"number": 7, "node_id": "issue", "body": "Edited"}

        def changed(path, etag, deadline=None):
            if "/issues?" in path:
                return Response(200, {}, [] if removed else [edited])
            if path.endswith("/issues/7"):
                return Response(404, {}, {}) if removed else Response(200, {}, edited)
            return rest(path, etag, deadline)

        def blocked(query, variables):
            if not started.is_set():
                started.set()
                if not release.wait(4):
                    raise TimeoutError("later read did not finish")
            return graphql(query, variables)

        self.github.graphql = blocked
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.request, path)
            try:
                self.assertTrue(started.wait(1))
                self.github.rest = changed
                with patch.object(self.github, "graphql", return_value=Response(503, {}, {})):
                    poller.poll(repo)
                sources = poller.snapshot(repo)
                self.assertEqual(sources["issues"]["data"].get(7), None if removed else edited)
                self.assertNotIn(7, sources["issue_details"]["data"])
                status, response = self.request(path)
                self.assertEqual(status, 404 if removed else 200)
                if not removed:
                    self.assertEqual(response["data"]["body"], "Edited")
            finally:
                release.set()
            self.assertEqual(old.result(timeout=2)[1]["data"]["body"], "Updated")

    def test_a_late_on_demand_read_cannot_supersede_a_newer_poll(self):
        path = self.url_path + "7"
        started, release = Event(), Event()
        graphql = self.github.graphql

        def blocked(query, variables):
            if not started.is_set():
                started.set()
                if not release.wait(4):
                    raise TimeoutError("poll did not finish")
            return graphql(query, variables)

        self.github.graphql = blocked
        with ThreadPoolExecutor(max_workers=1) as pool:
            old = pool.submit(self.request, path)
            try:
                self.assertTrue(started.wait(1))
                self.now += 1
                self.tracking.poller.poll("team/project")
                self.now += 1
            finally:
                release.set()
            self.assertEqual(old.result(timeout=2)[1]["data"]["body"], "Updated")
        self.assertEqual(self.request(path)[1]["data"]["body"], "Open issue")
        self.assertEqual(len(self.github.graph_calls), 2)

    def test_concurrent_misses_outside_the_poll_share_one_read(self):
        ready = Event()
        joined = Barrier(4, action=ready.set, timeout=4)
        graphql = self.github.graphql

        class SharedRead(Future):
            def result(self, timeout=None):
                if not ready.is_set():
                    joined.wait()
                return super().result(timeout)

        def blocked(query, variables):
            joined.wait()
            return graphql(query, variables)

        self.github.graphql = blocked
        with patch("fleet.tracking.poller.Future", SharedRead), ThreadPoolExecutor(max_workers=4) as pool:
            readers = [pool.submit(self.request, self.url_path + "9") for _ in range(4)]
            for reader in readers:
                status, sample = reader.result(timeout=4)
                self.assertEqual((status, sample["data"]["body"]), (200, "Old issue"))
        self.assertEqual(self.github.graph_calls, [{"ids": ["old"]}])
        self.assertEqual(len(self.github.rest_calls), 4)
        self.github.graphql = graphql
        self.assertEqual(self.request(self.url_path + "9")[0], 200)
        self.assertEqual(self.github.graph_calls, [{"ids": ["old"]}] * 2)

    def test_failed_refresh_does_not_poison_the_next_read(self):
        path = self.url_path + "9"
        graphql = self.github.graphql
        self.github.graphql = lambda *_: Response(503, {}, {})
        self.assertEqual(self.request(path)[0], 503)
        self.github.graphql = graphql
        self.assertEqual(self.request(path)[0], 200)
        self.assertEqual(self.request(path.replace("team/project", "team/other"))[0], 200)
        self.assertEqual(self.github.graph_calls, [{"ids": ["old"]}] * 2)

    def test_a_warm_issue_remains_available_during_and_after_a_failed_forced_read(self):
        self.tracking.poller.poll("team/project")
        path = self.url_path + "7"
        warm = self.request(path)
        self.assertEqual(warm[0], 200)
        started, release = Event(), Event()

        def blocked(query, variables):
            started.set()
            if not release.wait(4):
                raise TimeoutError("refresh was not released")
            return Response(503, {}, {})

        self.github.graphql = blocked
        with ThreadPoolExecutor(max_workers=2) as pool:
            refresh = pool.submit(self.request, path + "&fresh=1")
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(pool.submit(self.request, path).result(timeout=1), warm)
            finally:
                release.set()
            self.assertEqual(refresh.result(timeout=2)[0], 503)
        self.assertEqual(self.request(path), warm)

    def test_release_retry_sees_a_posted_marker_after_an_ordinary_read(self):
        client = TrackingClient(self.url)
        controls = SimpleNamespace(tracking=client, project=SimpleNamespace(repository="team/project"))
        operation = Release(controls, 9, {"id": "retry"})
        self.assertEqual(client.issue("team/project", 9)["comments"], [])
        rest = self.github.rest

        def after_post(path, etag, deadline=None):
            if "/comments?" in path:
                return Response(200, {}, [{"body": operation.marker}])
            return rest(path, etag, deadline)

        self.github.rest = after_post
        self.assertTrue(operation._commented())
