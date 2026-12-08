import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from time import sleep, time
from unittest import mock
from urllib.request import urlopen

import fleet.cli.serve as serve_module
from fleet.tracking.poller import Poller, Response
from fleet.tracking.supervise.code import record_restart
from tests.tracking.supervise.test_restart import RestartCase


class FlakyGitHub:
    up = False

    def __init__(self):
        self.release = Event()

    def rest(self, path, etag, deadline=None):
        if not self.up:
            raise OSError("offline")
        return Response(200, {}, {"workflow_runs": []} if "/actions/runs?" in path else [])

    def graphql(self, query, variables):
        return Response(200, {}, {"data": {"rateLimit": {"cost": 1}, "nodes": []}})


class PartialDetailsGitHub(FlakyGitHub):
    up = True

    def rest(self, path, etag, deadline=None):
        if "/actions/runs?" not in path and "/issues?" in path:
            return Response(200, {}, [{"number": 1, "node_id": "I_1"}])
        return super().rest(path, etag, deadline)

    def graphql(self, query, variables):
        return Response(200, {}, {"data": {"rateLimit": {"cost": 1}, "nodes": [None]}})


class HeldDetailsGitHub(PartialDetailsGitHub):
    def graphql(self, query, variables):
        self.release.wait(30)
        return super().graphql(query, variables)


class HeldPullsGitHub(FlakyGitHub):
    up = True

    def rest(self, path, etag, deadline=None):
        if "/pulls?" in path:
            self.release.wait(30)
        return super().rest(path, etag, deadline)


class HeldRepositoryGitHub(FlakyGitHub):
    up = True

    def rest(self, path, etag, deadline=None):
        if "sample/held" in path:
            self.release.wait(30)
        return super().rest(path, etag, deadline)


class FirstReadTest(RestartCase):
    def setUp(self):
        super().setUp()
        self.accounts.record_check(f"serve_restart:{self.started}", {
            "checked_at": time(), "target": self.started, "outcome": "exiting", "error": None})

    @contextmanager
    def serving(self, github, *repositories):
        projects = [{"repository": name, "board": 2} for name in repositories or ("sample/first",)]
        with (mock.patch("fleet.cli.serve.GitHubTransport", return_value=github),
              mock.patch("fleet.cli.serve.Poller", Poller),
              mock.patch("fleet.cli.serve.projects_at", return_value=({}, projects)),
              mock.patch("fleet.tracking.poller.INTERVAL", 0.05),
              ThreadPoolExecutor(max_workers=1) as executor):
            worker = executor.submit(self.serve, self.args)
            server = self.servers.get(timeout=5)
            try:
                yield server
            finally:
                github.release.set()
                server.shutdown()
                self.assertEqual(worker.result(timeout=15), 0)

    def reaches(self, condition):
        limit = time() + 10
        while not condition(self.record()) and time() < limit:
            sleep(0.02)
        self.assertTrue(condition(self.record()), self.record())

    def assert_started_while_held(self, github, *repositories):
        with self.serving(github, *repositories):
            self.reaches(lambda record: record["outcome"] == "started")
            self.assertFalse(github.release.is_set())

    def test_a_held_pulls_read_after_the_issues_read_does_not_delay_started(self):
        self.assert_started_while_held(HeldPullsGitHub())

    def test_held_issue_details_do_not_delay_started(self):
        self.assert_started_while_held(HeldDetailsGitHub())

    def test_a_held_second_repository_does_not_delay_started(self):
        self.assert_started_while_held(HeldRepositoryGitHub(), "sample/first", "sample/held")

    def test_a_held_first_poll_is_not_polled_again_past_its_deadline(self):
        github = HeldPullsGitHub()
        with mock.patch.object(Poller, "poll", autospec=True, side_effect=Poller.poll) as poll:
            with self.serving(github):
                self.reaches(lambda record: record["outcome"] == "started")
                sleep(0.3)
                self.assertEqual(poll.call_count, 1)

    def test_the_listener_serves_while_failed_reads_back_off_and_then_recover(self):
        github = FlakyGitHub()
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30), self.serving(github) as server:
            sleep(0.2)
            self.assertEqual((self.record()["outcome"], self.record()["attempts"]), ("starting", 0))
            for attempt, wait in ((1, serve_module.FIRST_READ_SECONDS), (2, 30), (3, 60), (4, 120)):
                self.now += wait
                self.reaches(lambda record: record["attempts"] == attempt)
                self.assertEqual(self.record()["outcome"], "starting")
                self.assertEqual(self.record()["retry_at"], self.now + 30 * 2 ** (attempt - 1))
            self.assertIn("first GitHub read", self.record()["error"])
            self.assertIn("OSError", self.record()["error"])
            with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                self.assertEqual(json.load(response)["restart"]["attempts"], 4)
            hook = serve_module.Supervisor.call_args.kwargs["on_stale"]
            hook()
            hook()
            self.orca.send_mail.assert_called_once()
            github.up = True
            self.reaches(lambda record: record["outcome"] == "started")
            self.assertIsNone(self.record()["error"])

    def test_a_process_replaced_while_waiting_on_github_opens_the_listener_again(self):
        record_restart(self.accounts, self.started, "starting", error="offline", attempts=2,
                       retry_at=self.now + 60)
        self.recover()
        self.assertEqual(self.record()["attempts"], 2)


if __name__ == "__main__":
    unittest.main()
