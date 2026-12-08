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
        self.paths = []

    def rest(self, path, etag, deadline=None):
        self.paths.append(path)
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


class HeldOfflineGitHub(FlakyGitHub):
    def rest(self, path, etag, deadline=None):
        self.paths.append(path)
        self.release.wait(30)
        raise OSError("timed out")


class RejectingGitHub(FlakyGitHub):
    up = True
    rejecting = True

    def rest(self, path, etag, deadline=None):
        if not self.rejecting:
            return super().rest(path, etag, deadline)
        self.paths.append(path)
        return Response(304, {}, None) if "/pulls?" in path else Response(200, {}, {"message": "unexpected"})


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

    def assert_no_more_reads(self, github, count, attempts):
        sleep(0.3)
        self.assertEqual((len(github.paths), self.record()["attempts"]), (count, attempts))

    def test_the_listener_serves_while_failed_reads_back_off_and_then_recover(self):
        github = FlakyGitHub()
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30), self.serving(github) as server:
            for attempt in range(1, 5):
                self.reaches(lambda record: record["attempts"] == attempt)
                due = self.now + 30 * 2 ** (attempt - 1)
                self.assertEqual((self.record()["outcome"], self.record()["retry_at"]), ("starting", due))
                self.now = due - 1
                self.assert_no_more_reads(github, 5 * attempt, attempt)
                with urlopen(f"http://127.0.0.1:{server.server_port}/api/status", timeout=5) as response:
                    self.assertEqual(json.load(response)["restart"]["attempts"], attempt)
                if attempt < 4:
                    self.now = due
            self.assertIn("first GitHub read", self.record()["error"])
            self.assertIn("OSError", self.record()["error"])
            hook = serve_module.Supervisor.call_args.kwargs["on_stale"]
            hook()
            hook()
            self.orca.send_mail.assert_called_once()
            github.up = True
            self.now = due
            self.reaches(lambda record: record["outcome"] == "started")
            self.assertIsNone(self.record()["error"])

    def test_a_read_still_in_flight_is_not_counted_as_failed_attempts(self):
        github = HeldOfflineGitHub()
        with self.serving(github):
            self.now += 3600
            self.assert_no_more_reads(github, 1, 0)
            self.assertEqual(self.record()["outcome"], "starting")

    def test_rejected_responses_do_not_count_as_started(self):
        github = RejectingGitHub()
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30), self.serving(github):
            self.reaches(lambda record: record["attempts"] == 1)
            self.assertEqual(self.record()["outcome"], "starting")
            github.rejecting = False
            self.now += 30
            self.reaches(lambda record: record["outcome"] == "started")

    def test_a_replaced_process_keeps_the_pending_retry_deadline(self):
        due = self.now + 60
        record_restart(self.accounts, self.started, "starting", error="offline", attempts=2, retry_at=due)
        github = FlakyGitHub()
        with mock.patch("fleet.tracking.supervise.code.RETRY_FIRST", 30), self.serving(github):
            self.assert_no_more_reads(github, 0, 2)
            self.assertEqual(self.record()["retry_at"], due)
            self.now = due
            self.reaches(lambda record: record["attempts"] == 3)
            self.assertEqual(len(github.paths), 5)

    def test_a_process_replaced_while_waiting_on_github_opens_the_listener_again(self):
        record_restart(self.accounts, self.started, "starting", error="offline", attempts=2,
                       retry_at=self.now + 60)
        self.recover()
        self.assertEqual(self.record()["attempts"], 2)


if __name__ == "__main__":
    unittest.main()
