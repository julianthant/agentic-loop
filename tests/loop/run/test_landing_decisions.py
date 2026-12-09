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

    def test_a_later_level_one_heading_is_the_written_title(self):
        name = self.tracking.rows[0]["title"]
        self.body.write_text(f"Title: {name}\n\nBefore.\n# Shipped title\nAfter.\n", encoding="utf-8")
        self.approve()
        self.assertEqual(self.pr["title"], "Shipped title")
        self.assertNotEqual(self.pr["title"], name)
        self.assertEqual(self.pr["body"], f"Closes #1\n\nTitle: {name}\n\nBefore.\nAfter.")
        self.assertNotIn("# Shipped title", self.pr["body"])

    def test_a_later_third_level_heading_is_the_written_title(self):
        self.body.write_text("Before.\n### Third level title ###\nAfter.\n", encoding="utf-8")
        self.approve()
        self.assertEqual(self.pr["title"], "Third level title")
        self.assertEqual(self.pr["body"], "Closes #1\n\nBefore.\n\nAfter.")
        self.assertNotIn("### Third level title ###", self.pr["body"])

    def test_landing_without_an_atx_heading_names_pr_body_and_skips_the_ticket_name(self):
        name = self.tracking.rows[0]["title"]
        self.body.write_text(f"Title: {name}\n\nNo heading here.\n", encoding="utf-8")
        self.review_push()
        self.check()
        self.writes.clear()
        self.assert_wait("the landing pr-body.md has no heading", "landing")
        self.assertFalse(any(fields.get("title") == name for _, _, fields in self.writes))
        self.assertIsNone(self.pr)

    def assert_published_fence(self, marker):
        self.body.write_text(
            f"Intro.\n{marker}sh\n# run the check\n{marker}\n## Area: real title\nAfter.\n",
            encoding="utf-8",
        )
        self.approve()
        self.assertEqual(self.pr["title"], "Area: real title")
        self.assertEqual(
            self.pr["body"],
            f"Closes #1\n\nIntro.\n{marker}sh\n# run the check\n{marker}\nAfter.",
        )
        self.assertNotIn("## Area: real title", self.pr["body"])

    def test_a_backtick_fence_before_the_heading_keeps_the_fenced_line(self):
        self.assert_published_fence("```")

    def test_a_tilde_fence_before_the_heading_keeps_the_fenced_line(self):
        self.assert_published_fence("~~~")

    def assert_fenced_hash_waits(self, marker):
        name = self.tracking.rows[0]["title"]
        self.body.write_text(f"Intro.\n{marker}sh\n# run the check\n{marker}\n", encoding="utf-8")
        self.review_push()
        self.check()
        self.writes.clear()
        self.assert_wait("the landing pr-body.md has no heading", "landing")
        self.assertFalse(any(fields.get("title") in {name, "run the check"} for _, _, fields in self.writes))
        self.assertIsNone(self.pr)

    def test_a_backtick_fence_without_a_heading_names_pr_body(self):
        self.assert_fenced_hash_waits("```")

    def test_a_tilde_fence_without_a_heading_names_pr_body(self):
        self.assert_fenced_hash_waits("~~~")

    def test_an_unclosed_fence_hides_a_later_heading_and_waits(self):
        name = self.tracking.rows[0]["title"]
        self.body.write_text("Intro.\n```sh\n# run the check\n## Area: real title\n", encoding="utf-8")
        self.review_push()
        self.check()
        self.writes.clear()
        self.assert_wait("the landing pr-body.md has no heading", "landing")
        self.assertFalse(any(fields.get("title") in {name, "run the check", "Area: real title"}
                             for _, _, fields in self.writes))
        self.assertIsNone(self.pr)

    def assert_setext_title(self, underline):
        self.body.write_text(f"Before.\n\nArea: real title\n{underline}\nAfter.\n", encoding="utf-8")
        self.approve()
        self.assertEqual(self.pr["title"], "Area: real title")
        self.assertEqual(self.pr["body"], "Closes #1\n\nBefore.\n\nAfter.")
        self.assertNotIn(underline.strip(), self.pr["body"])
        self.assertNotIn("Area: real title", self.pr["body"])

    def test_a_setext_heading_over_equals_is_the_written_title(self):
        self.assert_setext_title("  ===  ")

    def test_a_setext_heading_over_dashes_is_the_written_title(self):
        self.assert_setext_title("---")

    def test_a_bare_dash_rule_is_not_the_written_title(self):
        name = self.tracking.rows[0]["title"]
        self.body.write_text("Before.\n\n---\nAfter.\n", encoding="utf-8")
        self.review_push()
        self.check()
        self.writes.clear()
        self.assert_wait("the landing pr-body.md has no heading", "landing")
        self.assertFalse(any(fields.get("title") in {name, "---", "Before.", "After."}
                             for _, _, fields in self.writes))
        self.assertIsNone(self.pr)

    def assert_no_title(self, block):
        self.body.write_text(f"Intro.\n\n{block}\n", encoding="utf-8")
        self.review_push()
        self.check()
        self.writes.clear()
        self.assert_wait("the landing pr-body.md has no heading", "landing")
        self.assertIsNone(self.pr)

    def assert_later_title(self, block):
        self.body.write_text(f"{block}\n\n## Area: real title\n", encoding="utf-8")
        self.approve()
        self.assertEqual(self.pr["title"], "Area: real title")
        self.assertEqual(self.pr["body"], f"Closes #1\n\n{block}")

    def test_a_list_item_is_not_a_title(self):
        self.assert_no_title("- second check passed\n---")

    def test_a_list_item_keeps_the_later_title(self):
        self.assert_later_title("- second check passed\n---")

    def test_a_numbered_item_is_not_a_title(self):
        self.assert_no_title("1. step\n===")

    def test_a_numbered_item_keeps_the_later_title(self):
        self.assert_later_title("1. step\n===")

    def test_a_quote_is_not_a_title(self):
        self.assert_no_title("> quoted output\n---")

    def test_a_quote_keeps_the_later_title(self):
        self.assert_later_title("> quoted output\n---")

    def test_a_closing_html_tag_is_not_a_title(self):
        self.assert_no_title("</details>\n---")

    def test_a_closing_html_tag_keeps_the_later_title(self):
        self.assert_later_title("</details>\n---")

    def test_a_lazy_list_line_is_not_a_title(self):
        self.assert_no_title("- item\ncontinued\n---")

    def test_a_lazy_list_line_keeps_the_later_title(self):
        self.assert_later_title("- item\ncontinued\n---")

    def test_a_wrapped_paragraph_is_not_a_title(self):
        self.assert_no_title("First line\nsecond line\n---")

    def test_a_wrapped_paragraph_keeps_the_later_title(self):
        self.assert_later_title("First line\nsecond line\n---")

    def test_a_list_item_fence_is_not_a_title(self):
        self.assert_no_title("- ```sh\n  # run the check\n  run the check\n  ```")

    def test_a_list_item_fence_keeps_the_later_title(self):
        self.assert_later_title("- ```sh\n  # run the check\n  run the check\n  ```")

    def test_an_html_comment_is_not_a_title(self):
        self.assert_no_title("<!--\n# draft note\n-->")

    def test_an_html_comment_keeps_the_later_title(self):
        self.assert_later_title("<!--\n# draft note\n-->")

    def test_an_inline_opened_comment_is_not_a_title(self):
        self.assert_no_title("Intro. <!--\n# draft note\n-->")

    def test_an_inline_opened_comment_keeps_the_later_title(self):
        self.assert_later_title("Intro. <!--\n# draft note\n-->")

    def test_a_comment_inside_details_is_not_a_title(self):
        self.assert_no_title("<details>\n<!--\n\n# draft note\n-->\n</details>")

    def test_a_comment_inside_details_keeps_the_later_title(self):
        self.assert_later_title("<details>\n<!--\n\n# draft note\n-->\n</details>")

    def test_a_preformatted_block_is_not_a_title(self):
        self.assert_no_title("<pre>\n\n# draft note\n</pre>")

    def test_a_preformatted_block_keeps_the_later_title(self):
        self.assert_later_title("<pre>\n\n# draft note\n</pre>")

    def test_a_comment_marker_in_inline_code_does_not_hide_the_heading(self):
        self.assert_later_title("Skips `<!--` markers.")
