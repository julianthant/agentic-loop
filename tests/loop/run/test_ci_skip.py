import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli import main
from fleet.post_signature import signed
from fleet.store import open_project
from fleet.store.ci_skips import ci_skip, record_ci_skip
from fleet.tracking.api import Project as TrackedProject, Tracking, make_server

from .support import REPO, row
from .test_landing import LandingCase
from .test_review_rounds import ReviewCase
from .test_rounds import SHA, RoundPoller, run

OTHER = "2" * 40


class SkipPoller(RoundPoller):
    def issue(self, repository, number, *, caller="issues"):
        return row(number, status="In Progress"), {"cards": []}

    def comments(self, repository, number):
        return []


class SkippedTaskCITest(ReviewCase):
    def skip(self, sha=SHA):
        ticket = self.ticket()
        with open_project(self.project.database) as store:
            store._connection.execute("INSERT INTO ci_skips VALUES (?, ?, ?, ?, ?, ?)",
                                      (*ticket.key, sha, "runner outage", "https://github.test/c/skip", 0))
            store._connection.commit()

    def test_a_skipped_head_starts_its_review_without_a_task_ci_run(self):
        self.push()
        self.skip()
        for _ in range(3):
            self.check()
        self.assertIn(self.ticket().state, ("ci_green", "reviewing"))
        self.assertEqual(self.reviewer().commit, SHA)
        self.assertEqual(len(self.reviewers()), 1)

    def test_a_skip_for_another_commit_leaves_the_head_waiting_on_task_ci(self):
        self.push()
        self.skip(OTHER)
        for _ in range(3):
            self.check()
        self.assertEqual(self.ticket().state, "ci_pending")
        self.assertEqual(self.reviewers(), [])
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, SHA)

    def test_a_ui_ticket_is_not_cleared_by_a_skip(self):
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        self.push()
        self.skip()
        for _ in range(3):
            self.check()
        self.assertEqual(self.ticket().state, "ci_pending")
        self.assertEqual(self.reviewers(), [])

    def test_a_ticket_reclassified_as_ui_after_the_skip_settles_still_needs_task_ci(self):
        self.loop.projects = [replace(self.project, ui_review=False)]
        self.push()
        self.skip()
        self.check()
        self.assertEqual(self.ticket().state, "ci_green")
        self.tracking.rows[0]["body"] = "Tier: normal\nKind: ui\nBranch: `task/a`"
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("ci_pending", SHA))
        self.assertEqual(self.reviewers(), [])
        self.runs(run(conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.reviewers()), ("push", []))

    def test_recording_needs_the_round_still_waiting_on_that_head(self):
        self.push()
        ticket = self.ticket()
        with open_project(self.project.database) as store:
            self.assertFalse(record_ci_skip(store, SimpleNamespace(key=ticket.key, head_sha=OTHER), "outage", "url"))
            self.assertTrue(record_ci_skip(store, ticket, "outage", "url"))
            self.assertTrue(record_ci_skip(store, ticket, "again", "other"))
            rows = store._connection.execute("SELECT head_sha, reason, comment FROM ci_skips").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(SHA, "outage", "url")])


class SkipCommandTest(ReviewCase):
    def setUp(self):
        super().setUp()
        tracking = Tracking({REPO: TrackedProject(self.project.database)}, SkipPoller(),
                            accounts_database=self.accounts.path)
        server = make_server(("127.0.0.1", 0), tracking, token="shared",
                             operator_digest=sha256(b"private").hexdigest())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.operator = {"FLEET_API_URL": f"http://127.0.0.1:{server.server_port}", "FLEET_API_TOKEN": "shared",
                         "FLEET_OPERATOR_TOKEN": "private", "FLEET_ROLE": ""}

    def recorded_skip(self):
        with open_project(self.project.database) as store:
            return ci_skip(store, REPO, 1, SHA)

    def skip_ci(self):
        out, error = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.operator), redirect_stdout(out), redirect_stderr(error):
            code = main(["skip-ci", "1", "--reason", "runner outage", "--project", str(self.project.root)])
        self.assertEqual(code, 0, error.getvalue())
        return json.loads(out.getvalue())

    def test_the_command_posts_once_before_recording_and_the_stored_skip_starts_the_review(self):
        self.push()
        posts = []

        def post(repo, number, body, *, by):
            posts.append((repo, number, signed(body, by), self.recorded_skip()))
            return "https://github.test/c/skip"

        self.comment.side_effect = post
        self.assertEqual([self.skip_ci()["posted"] for _ in range(2)], [True, False])
        [(repo, number, body, recorded)] = posts
        self.assertEqual((repo, number, recorded), (REPO, 1, None))
        self.assertIn(SHA, body)
        self.assertIn("Reason: runner outage", body)
        self.assertTrue(body.endswith("\n\nPosted by Fleet"))
        self.assertEqual(self.recorded_skip()["comment"], "https://github.test/c/skip")
        self.assertEqual(self.tracking.workflow_runs, {})
        for _ in range(3):
            self.check()
        self.assertEqual(self.reviewer().commit, SHA)
        self.assertEqual(len(self.reviewers()), 1)

    def test_a_failed_run_read_before_the_skip_was_recorded_does_not_start_a_ci_round(self):
        self.push()
        self.runs(run())
        replies = []

        def commit_runs(repo, sha):
            if not replies:
                replies.append(self.skip_ci())
            return self.tracking.workflow_runs

        self.tracking.commit_runs = commit_runs
        self.check()
        self.assertEqual([reply["posted"] for reply in replies], [True])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_pending", 0))
        for _ in range(3):
            self.check()
        self.assertEqual((self.reviewer().commit, len(self.reviewers())), (SHA, 1))
        self.assertEqual((self.ticket().ci_rounds, self.coders()), (0, []))


class SkippedTaskCILandingTest(LandingCase):
    def test_landing_still_waits_for_landing_ci_on_a_skipped_head(self):
        self.draft("CLEAN")
        self.push(self.reviewed)
        ticket = self.ticket()
        with open_project(self.project.database) as store:
            self.assertTrue(record_ci_skip(store, ticket, "runner outage", "https://github.test/c/skip"))
        for _ in range(3):
            self.check()
        self.assertTrue(self.verdict("PUSH", self.reviewed)["accepted"])
        for _ in range(3):
            self.check()
        merged_head = self.remote_sha()
        self.assertNotEqual(merged_head, self.reviewed)
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
            self.assertNotIn("merge", [call.args[0][1] for call in gh.call_args_list])
            self.assertEqual(self.ticket().state, "landing")
            self.runs(run(merged_head, conclusion="success", number=102))
            self.check()
        self.assertEqual([call.args[0][1] for call in gh.call_args_list][-1], "merge")
