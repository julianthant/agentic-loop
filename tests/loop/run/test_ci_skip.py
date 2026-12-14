from types import SimpleNamespace
from unittest.mock import patch

from fleet.store import open_project
from fleet.store.ci_skips import record_ci_skip

from .test_landing import LandingCase
from .test_review_rounds import ReviewCase
from .test_rounds import SHA, run

OTHER = "2" * 40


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

    def test_recording_needs_the_round_still_waiting_on_that_head(self):
        self.push()
        ticket = self.ticket()
        with open_project(self.project.database) as store:
            self.assertFalse(record_ci_skip(store, SimpleNamespace(key=ticket.key, head_sha=OTHER), "outage", "url"))
            self.assertTrue(record_ci_skip(store, ticket, "outage", "url"))
            self.assertTrue(record_ci_skip(store, ticket, "again", "other"))
            rows = store._connection.execute("SELECT head_sha, reason, comment FROM ci_skips").fetchall()
        self.assertEqual([tuple(row) for row in rows], [(SHA, "outage", "url")])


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
