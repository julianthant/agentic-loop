import inspect
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from fleet.github.checkout import git
from fleet.loop.run.inputs import TrackingClient, TrackingError, _refusal
from fleet.store import open_project

from .support import REPO
from .test_landing import LandingCase
from .test_rounds import BRANCH, run
from .test_sample_retry import Script, envelope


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

    def issue_decisions(self, result, issue=1):
        return [row for row in result["decisions"] if row["issue"] == issue]

    def place_landing(self, state):
        if state == "push":
            self.assertEqual(self.ticket().state, "push")
            return
        with open_project(self.project.database) as store:
            self.assertTrue(store.enter_landing(self.ticket(), state, base=self.base))
        self.assertEqual(self.ticket().state, state)

    def fail_landing_reads(self, messages, *, lookup=None):
        real = getattr(self, "_fresh_issue", self.tracking.fresh_issue)
        self._fresh_issue = real
        seen = []

        def fresh_issue(repo, number):
            landing = any(frame.filename.endswith("fleet/loop/run/landing.py") for frame in inspect.stack())
            if not landing:
                return real(repo, number)
            message = messages[len(seen)] if len(seen) < len(messages) else None
            seen.append(message)
            if message is not None:
                raise TrackingError(message)
            return (lookup or real)(repo, number)

        self.tracking.fresh_issue = fresh_issue
        return seen

    def refusal(self, stale, error=None):
        return _refusal("issues", REPO, {"stale": stale, "error": error})

    def test_one_non_stale_tracking_error_retries_on_the_next_check(self):
        self.review_push()
        message = self.refusal(False)
        for state in ("push", "landing", "landing_check"):
            with self.subTest(state=state):
                self.place_landing(state)
                seen = self.fail_landing_reads([message, message])
                self.check()
                self.assertEqual((self.ticket().state, seen), (state, [message]))
                observed = self.check()
                self.assertEqual(self.issue_decisions(observed), [])
                self.assertEqual((self.ticket().state, seen), (state, [message, message]))

    def test_a_retried_tracking_read_advances_landing_without_a_decision(self):
        self.review_push()
        message = self.refusal(False)
        seen = self.fail_landing_reads([message])
        self.check()
        self.assertEqual((self.ticket().state, seen), ("push", [message]))
        observed = self.check()
        self.assertEqual(self.issue_decisions(observed), [])
        self.assertEqual(self.ticket().state, "landing")
        self.assertEqual(seen, [message, None])
        followed = self.check()
        self.assertFalse(any(message in row["reason"] for row in followed["decisions"]))

    def test_three_identical_tracking_errors_raise_one_decision(self):
        self.review_push()
        message = self.refusal(False, error="landing sample")
        seen = self.fail_landing_reads([message, message, message])
        self.check()
        self.assertEqual(self.issue_decisions(self.check()), [])
        self.assertEqual(self.issue_decisions(self.check()), [])
        self.assertEqual(seen, [message, message, message])
        self.assertEqual(self.ticket().state, "push")
        [decision] = self.issue_decisions(self.check())
        self.assertIn(message, decision["reason"])
        self.assertEqual((self.ticket().state, seen), ("push", [message, message, message]))

    def test_landing_retries_transport_errors_before_raising_one_decision(self):
        self.review_push()
        url = "http://tracking.example"
        samples = [error for _ in range(3) for error in
                   (TimeoutError("first timeout"), HTTPError(url, 503, "last failure", {}, None))]
        script = Script(samples)
        client = TrackingClient(url, opener=script)
        self.fail_landing_reads([], lookup=client.fresh_issue)
        with patch("fleet.loop.run.inputs.sleep") as wait:
            for _ in range(3):
                self.assertEqual(self.issue_decisions(self.check()), [])
            [decision] = self.issue_decisions(self.check())
        self.assertIn("HTTP Error 503: last failure", decision["reason"])
        self.assertNotIn("first timeout", decision["reason"])
        self.assertEqual((len(script.calls), wait.call_count), (6, 3))

    def test_landing_recovers_from_a_transport_error_in_the_same_check(self):
        self.review_push()
        url = "http://tracking.example"
        script = Script([HTTPError(url, 503, "unavailable", {}, None), envelope(self.tracking.rows[0])])
        client = TrackingClient(url, opener=script)
        self.fail_landing_reads([], lookup=client.fresh_issue)
        with patch("fleet.loop.run.inputs.sleep") as wait:
            self.assertEqual(self.issue_decisions(self.check()), [])
        self.assertEqual((self.ticket().state, len(script.calls)), ("landing", 2))
        wait.assert_called_once_with(1)

    def test_a_different_tracking_error_before_three_repeats_raises_no_decision(self):
        self.review_push()
        first, second = self.refusal(False, error="one"), self.refusal(False, error="two")
        seen = self.fail_landing_reads([first, first, second, second])
        for _ in range(4):
            self.assertEqual(self.issue_decisions(self.check()), [])
        self.assertEqual((self.ticket().state, seen), ("push", [first, first, second, second]))

    def test_a_run_refusal_without_a_stale_marker_retries_without_a_decision(self):
        self.review_push()
        message = f"tracking has no fresh runs for {REPO}@{self.reviewed}"
        seen = self.fail_landing_reads([message, message])
        self.check()
        self.assertEqual(self.issue_decisions(self.check()), [])
        self.assertEqual((self.ticket().state, seen), ("push", [message, message]))

    def assert_stale_sample_decides(self, stale):
        self.review_push()
        message = self.refusal(stale, error="stale sample")
        seen = self.fail_landing_reads([message, message, message])
        self.check()
        [decision] = self.issue_decisions(self.check())
        self.assertIn(message, decision["reason"])
        self.assertEqual(self.ticket().state, "push")
        self.assertLess(len(seen), 3)

    def test_a_stale_true_sample_raises_a_decision_on_that_occurrence(self):
        self.assert_stale_sample_decides(True)

    def test_a_truthy_stale_marker_raises_a_decision_on_that_occurrence(self):
        self.assert_stale_sample_decides("second-sample-was-stale")
