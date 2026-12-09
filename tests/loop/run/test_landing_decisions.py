from types import SimpleNamespace
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.store import open_project

from .test_landing import LandingCase
from .test_rounds import BRANCH, run


class LandingDecisionTest(LandingCase):
    def test_failed_merge_names_the_operation_without_command_output(self):
        self.review_push()

        def run_git(path, *args):
            if "merge" in args:
                return 1, f"fatal: could not update {self.worktree}/.git/index"
            return git(path, *args)

        with patch("fleet.github.landing.git", side_effect=run_git):
            self.check()
            [decision] = self.check()["decisions"]
        self.assertEqual(decision["reason"], "git merge failed during landing")
        self.assertEqual(self.remote_sha(), self.reviewed)

    def test_pr_targeting_the_wrong_base_keeps_the_rejection_reason(self):
        self.draft("CLEAN")
        self.pr["baseRefName"] = "wrong-base"
        self.review_push()
        self.check()
        self.check()
        [decision] = self.check()["decisions"]
        self.assertEqual(decision["reason"],
                         "ticket branch has a pull request targeting a different base or more than one pull request")
        self.assertTrue(self.pr["isDraft"])

    def assert_wait(self, reason, state="push"):
        self.check()
        [decision] = self.check()["decisions"]
        self.assertEqual((decision["issue"], decision["reason"], self.ticket().state), (1, reason, state))
        self.assertEqual(self.remote_sha(), self.reviewed)

    def lose_head(self, lost):
        self.remote_head.side_effect = lambda repo, branch: None if branch == lost else self.remote_sha(branch)

    def test_push_on_a_stale_recorded_base_lands_despite_finder_files(self):
        self.review_push()
        with open_project(self.project.database) as store:
            self.assertTrue(store.enter_landing(self.ticket(), "push", base=self.command("rev-parse", f"{self.base}^")))
        (self.worktree / "web").mkdir()
        for path in (self.worktree / ".DS_Store", self.worktree / "web" / ".DS_Store"):
            path.write_bytes(b"finder")
        self.check()
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.landing_base), ("landing", self.base))
        self.command("merge-base", "--is-ancestor", self.base, ticket.head_sha)
        self.assertEqual(self.check()["decisions"], [])

    def test_push_without_a_task_branch_head_shows_the_wait(self):
        self.review_push()
        self.lose_head(BRANCH)
        self.assert_wait("no fresh task branch head for landing")

    def test_push_without_a_base_branch_head_shows_the_wait(self):
        self.review_push()
        self.lose_head("main")
        self.assert_wait("no fresh base branch head for landing")

    def test_push_on_a_moved_ticket_branch_shows_the_wait(self):
        self.review_push()
        self.tracking.rows[0]["body"] = self.tracking.rows[0]["body"].replace(BRANCH, "task/b")
        self.assert_wait("the ticket branch no longer matches the reviewed round")

    def test_push_before_the_outgoing_worker_stops_shows_the_wait(self):
        self.review_push()
        with patch("fleet.loop.run.landing.parking.owns_round", return_value=False), \
                patch("fleet.loop.run.landing.stop_confirmed", return_value=False):
            self.assert_wait("waiting for the outgoing worker to stop before landing")

    def test_push_from_a_changed_checkout_on_another_branch_shows_the_wait(self):
        self.review_push()
        self.command("switch", "--detach")
        (self.worktree / "notes.txt").write_text("local\n", encoding="utf-8")
        self.assert_wait("landing worktree does not match the ticket branch")

    def assert_body_wait(self, damage, reason):
        self.review_push()
        self.check()
        damage()
        self.assert_wait(reason, "landing")

    def test_landing_without_a_body_file_shows_the_wait(self):
        self.assert_body_wait(self.body.unlink, "the landing pr-body.md is missing")

    def test_landing_with_an_undecodable_body_file_shows_the_wait(self):
        self.assert_body_wait(lambda: self.body.write_bytes(b"\xff"), "the landing pr-body.md could not be read")

    def test_a_metadata_gate_wait_shows_its_reason(self):
        self.draft("CLEAN")
        self.review_push()
        self.check()
        self.check()
        self.reviewed = self.remote_sha()
        self.runs(run(self.reviewed, conclusion="success", number=102))
        self.metadata_required.return_value = True
        reason = "the PR metadata changed after Fleet recorded it"
        checks = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=checks), \
                patch("fleet.loop.run.landing.metadata.gate", return_value=reason):
            self.assert_wait(reason, "landing")

    def test_a_push_that_stops_advancing_without_an_error_shows_how_long(self):
        self.review_push()
        with patch("fleet.loop.run.landing.advance"):
            self.check()
            self.assertEqual(self.check()["decisions"], [])
            self.clock.now += 16 * 60 + 30
            decisions = self.check()["decisions"]
        self.assertEqual([(row["issue"], row["reason"]) for row in decisions], [(1, "push has not advanced for 16 min")])

    def test_the_title_first_line_is_written_and_left_out_of_the_body(self):
        self.body.write_text("Title: Area: real title\n\n## Summary\nAfter.\n", encoding="utf-8")
        self.approve()
        self.assertEqual(self.pr["title"], "Area: real title")
        self.assertEqual(self.pr["body"], "Closes #1\n\n## Summary\nAfter.")

    def assert_untitled_waits(self, text):
        self.body.write_text(text, encoding="utf-8")
        self.review_push()
        self.check()
        self.writes.clear()
        self.assert_wait("the landing pr-body.md has no Title: first line", "landing")
        self.assertEqual(self.writes, [])
        self.assertIsNone(self.pr)

    def test_a_heading_is_not_a_title(self):
        self.assert_untitled_waits("# Area: real title\n\nAfter.\n")

    def test_a_title_line_below_the_first_line_waits(self):
        self.assert_untitled_waits("Intro.\nTitle: Area: real title\n")

    def test_an_empty_title_line_waits(self):
        self.assert_untitled_waits("Title: \n\nAfter.\n")
