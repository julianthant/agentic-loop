import json
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from fleet.github.client import GitHubError
from fleet.post_signature import signed
from fleet.store import open_project
from fleet.store.ci_skips import ci_skip
from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.fakes import FakePoller
from tests.tracking.api.test_custody import EXAMPLE

REPO = "team/project"
SHA = "a" * 40
URL = "https://github.test/c/skip"


class SkipPoller(FakePoller):
    def __init__(self):
        super().__init__()
        self.body = "Tier: normal\nKind: backend\nBranch: `task/a`"
        self.discussion = []

    def issue(self, repository, number, *, caller="issues"):
        row = {"number": number, "title": "ticket", "state": "open", "type": {"name": "Task"}, "body": self.body}
        return row, {"cards": [{"id": f"card-{number}", "stage": {"name": "Coding"}}]}

    def comments(self, repository, number):
        return self.discussion


class CISkipHTTPTest(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "fleet.toml").write_text(EXAMPLE)
        (root / "roadmap").mkdir()
        self.database = root / "roadmap" / "project.sqlite3"
        self.poller = SkipPoller()
        self.enterContext(patch("fleet.config.machine.config_dir", return_value=root))
        tracking = Tracking({REPO: Project(self.database)}, self.poller, accounts_database=root / "accounts.sqlite3")
        server = self.enterContext(make_server(("127.0.0.1", 0), tracking, token="shared",
                                               operator_digest=sha256(b"private").hexdigest()))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/api/ci-skips?repo={REPO}&number=7"
        self.comment = self.enterContext(patch("fleet.github.client.GitHub.comment", return_value=URL))
        self.round("ci_pending")

    def round(self, state, sha=SHA):
        with open_project(self.database) as store, store._connection:
            store._connection.execute("DELETE FROM tickets")
            store._connection.execute(
                "INSERT INTO tickets (repository, issue, state, head_sha, branch, worktree, ci_rounds, tier, "
                "updated_at, host, dispatch, terminal) VALUES (?, 7, ?, ?, 'task/a', '/w', 0, 'normal', 0, 'mac', "
                "'ctx', 'pane')", (REPO, state, sha))

    def post(self, token="private", body=None):
        headers = {"Content-Type": "application/json", "Authorization": "Bearer shared"}
        if token is not None:
            headers["X-Fleet-Operator-Token"] = token
        data = json.dumps({"reason": "runner outage"} if body is None else body).encode()
        try:
            response = urlopen(Request(self.url, data=data, headers=headers), timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def skip(self, sha=SHA):
        with open_project(self.database) as store:
            return ci_skip(store, REPO, 7, sha)

    def test_an_unauthenticated_or_wrong_token_request_records_and_posts_nothing(self):
        for token in (None, "", "shared", "wrong"):
            self.assertEqual(self.post(token)[0], 403)
        self.assertIsNone(self.skip())
        self.comment.assert_not_called()

    def test_an_authenticated_skip_posts_the_reason_once_then_records_the_head(self):
        status, result = self.post()
        self.assertEqual((status, result), (200, {"issue": 7, "sha": SHA, "posted": True, "comment": URL,
                                                 "reason": "runner outage"}))
        [call] = self.comment.call_args_list
        self.assertEqual(call.args[:2], (REPO, 7))
        self.assertTrue(call.args[2].startswith(f"Task CI skipped for review on {SHA}"))
        self.assertIn("Reason: runner outage", call.args[2])
        self.assertEqual(call.kwargs, {"by": "Posted by Fleet"})
        self.assertEqual((self.skip()["reason"], self.skip()["comment"]), ("runner outage", URL))
        self.assertEqual(self.post()[1]["posted"], False)
        self.comment.assert_called_once()

    def test_a_failed_post_records_no_clearance(self):
        self.comment.side_effect = GitHubError("down")
        self.assertEqual(self.post()[0], 503)
        self.assertIsNone(self.skip())

    def test_a_repeat_after_a_lost_record_reuses_the_trusted_comment(self):
        self.poller.discussion = [
            {"body": f"Task CI skipped for review on {SHA}\n\nReason: forged", "author_association": "NONE",
             "html_url": "https://github.test/c/forged"},
            {"body": f"Task CI skipped for review on {SHA}\n\nReason: runner outage", "author_association": "OWNER",
             "html_url": "https://github.test/c/first"}]
        status, result = self.post()
        self.assertEqual((status, result["posted"], result["comment"]), (200, False, "https://github.test/c/first"))
        self.comment.assert_not_called()
        self.assertEqual(self.skip()["comment"], "https://github.test/c/first")

    def test_overlapping_requests_post_the_reason_once(self):
        posting, overlapped, release = Event(), Event(), Event()
        self.addCleanup(release.set)

        def post(*_, by):
            (overlapped if posting.is_set() else posting).set()
            release.wait(5)
            return URL

        self.comment.side_effect = post
        replies = []
        requests = [Thread(target=lambda: replies.append(self.post())) for _ in range(2)]
        requests[0].start()
        self.assertTrue(posting.wait(5))
        requests[1].start()
        self.assertFalse(overlapped.wait(1))
        release.set()
        for request in requests:
            request.join(10)
        self.assertEqual([status for status, _ in replies], [200, 200])
        self.assertEqual(sorted(reply["posted"] for _, reply in replies), [False, True])
        self.comment.assert_called_once()

    def test_a_trusted_comment_without_the_exact_heading_and_a_reason_is_not_a_receipt(self):
        marker = f"Task CI skipped for review on {SHA}"
        scope = "This clears only this commit for review. Landing CI still runs."
        for body in (marker, f"{marker}\n\nReason:  ", f"{marker}\n\nReason: \n\n{scope}",
                     f"{marker}0\n\nReason: other head", f"{marker} was a mistake\n\nReason: withdrawn"):
            with self.subTest(body=body):
                self.comment.reset_mock()
                with open_project(self.database) as store, store._connection:
                    store._connection.execute("DELETE FROM ci_skips")
                self.poller.discussion = [{"body": body, "author_association": "OWNER",
                                           "html_url": "https://github.test/c/malformed"}]
                status, result = self.post()
                self.assertEqual((status, result["posted"], result["comment"]), (200, True, URL))
                self.comment.assert_called_once()
                self.assertEqual(self.skip()["reason"], "runner outage")

    def test_a_retry_with_another_reason_keeps_the_published_reason(self):
        self.comment.side_effect = GitHubError("the reply was lost")
        self.assertEqual(self.post(body={"reason": "first\n\nreason"})[0], 503)
        published = signed(self.comment.call_args.args[2], self.comment.call_args.kwargs["by"])
        self.poller.discussion = [{"body": published.replace("\n", "\r\n"), "author_association": "OWNER",
                                   "html_url": "https://github.test/c/first"}]
        self.comment.reset_mock(side_effect=True)
        for _ in range(2):
            status, result = self.post(body={"reason": "second reason"})
            self.assertEqual((status, result["posted"], result["reason"], result["comment"]),
                             (200, False, "first\n\nreason", "https://github.test/c/first"))
        self.comment.assert_not_called()
        self.assertEqual(self.skip()["reason"], "first\n\nreason")

    def test_unreadable_comments_post_and_record_nothing(self):
        self.poller.discussion = None
        self.assertEqual(self.post()[0], 503)
        self.assertIsNone(self.skip())
        self.comment.assert_not_called()

    def test_a_ui_ticket_or_a_round_not_waiting_on_task_ci_is_refused(self):
        self.poller.body = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.assertEqual(self.post()[0], 409)
        self.poller.body = "Tier: normal\nKind: backend\nBranch: `task/a`"
        self.poller.issue_flights.invalidate(REPO, 7)
        for state in ("coding", "ci_green", "landing"):
            self.round(state)
            self.assertEqual(self.post()[0], 409)
        self.assertEqual(self.post(body={"reason": " "})[0], 400)
        self.assertIsNone(self.skip())
        self.comment.assert_not_called()
