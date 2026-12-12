from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase

from fleet.loop.run.inputs import TrackingClient
from fleet.loop.run.landing_tracking import fresh_issue
from fleet.tracking.api import Project, Tracking, make_server
from fleet.tracking.poller import Poller, Response

REPO = "team/project"
LANDING = 8


class SlowComments:
    def __init__(self, peer):
        self.peer = peer
        self.blocked = Event()
        self.release = Event()

    def rest(self, path, etag, deadline=None):
        issue, _, endpoint = path.split("/issues/")[1].partition("/")
        number = int(issue)
        if not endpoint:
            return Response(200, {}, {"number": number, "node_id": issue,
                                     "sub_issues_summary": {"total": 0},
                                     "issue_dependencies_summary": {"total_blocked_by": 0}})
        if number == self.peer and not self.blocked.is_set():
            self.blocked.set()
            if not self.release.wait(12):
                raise TimeoutError("test did not release the peer reader")
            return Response(200, {"etag": '"queued"'}, [{"body": "Earlier comments"}])
        if etag == '"fresh"':
            return Response(304, {}, None)
        return Response(200, {"etag": '"fresh"'}, [{"body": "New ruling"}])

    def graphql(self, query, variables):
        return Response(200, {}, {"data": {"nodes": [
            {"id": node_id, "parent": None,
             "projectItems": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
            for node_id in variables["ids"]
        ], "rateLimit": {"cost": 1}}})


class FreshIssueContentionTest(TestCase):
    def test_landing_read_completes_while_another_issue_read_waits_on_github(self):
        self.assert_landing_reads_fresh_comments(peer=7)

    def test_same_issue_shares_details_while_both_comment_reads_revalidate(self):
        self.assert_landing_reads_fresh_comments(peer=LANDING)

    def assert_landing_reads_fresh_comments(self, *, peer):
        github = SlowComments(peer)
        poller = Poller([{"repository": REPO, "board": 1}], github)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tracking = Tracking({REPO: Project(Path(directory.name) / "project.sqlite3", board=1)}, poller)
        server = make_server(("127.0.0.1", 0), tracking)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        client = TrackingClient(f"http://127.0.0.1:{server.server_port}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            other = pool.submit(client.fresh_issue, REPO, peer)
            try:
                self.assertTrue(github.blocked.wait(4), "the peer reader did not reach GitHub")
                landing = pool.submit(fresh_issue, client, REPO, LANDING)
                self.assertEqual(landing.result(timeout=4)["comments"], [{"body": "New ruling"}])
            finally:
                github.release.set()
            self.assertEqual(other.result(timeout=4)["comments"], [{"body": "Earlier comments"}])

        issues = 1 if peer == LANDING else 2
        self.assertEqual(poller.status()["rest"]["counted_last_hour"], issues + 2)
        self.assertEqual(poller.status()["graphql"]["counted_last_hour"], issues)
        self.assertEqual(fresh_issue(client, REPO, LANDING)["comments"], [{"body": "New ruling"}])
        self.assertEqual(poller.status()["rest"]["not_modified_last_hour"], 1)
