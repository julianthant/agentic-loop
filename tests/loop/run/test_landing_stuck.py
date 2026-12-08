from types import SimpleNamespace
from unittest.mock import Mock, patch

from fleet.github.client import GitHubError
from fleet.loop.run import parking
from fleet.loop.run.reviews import advance_unleased
from fleet.store import open_project

from .test_landing import LandingCase
from .test_rounds import BRANCH, run


class StuckRoundTest(LandingCase):
    def finder_files(self):
        (self.worktree / "web").mkdir(exist_ok=True)
        for path in (self.worktree / ".DS_Store", self.worktree / "web" / ".DS_Store"):
            path.write_bytes(b"finder")

    def test_push_with_untracked_finder_files_lands_a_draft_of_unknown_mergeability(self):
        self.draft("UNKNOWN")
        self.review_push()
        self.finder_files()
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.finder_files()
        self.check()
        merged_head = self.remote_sha()
        self.command("merge-base", "--is-ancestor", self.base, merged_head)
        self.runs(run(merged_head, conclusion="success", number=102))
        self.finder_files()
        result = SimpleNamespace(returncode=0, stdout=b"[]", stderr=b"")
        with patch("fleet.github.landing.gh", return_value=result) as gh:
            self.check()
        self.assertEqual([call.args[0][1] for call in gh.call_args_list], ["checks", "ready", "merge"])
        self.assertEqual((self.leases(), self.coders()), ([], []))

    def test_ci_pending_conflict_without_a_task_run_starts_a_conflict_coder_in_one_check(self):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET ci_rounds = 2")
        self.assertEqual(self.ticket().ci_rounds, 2)
        self.check()
        [coder] = self.coders()
        self.assertIn(f"Merge base {self.base}", coder["brief"])
        self.assertIn("shared.txt", coder["brief"])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("coding", 2))
        self.assertEqual(self.remote_sha(), self.reviewed)

    def assert_dirty_draft_with_a_run_starts_a_conflict_coder(self, **fields):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs(run(self.reviewed, **fields))
        self.check()
        [coder] = self.coders()
        self.assertIn(f"Merge base {self.base}", coder["brief"])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("coding", 0))

    def test_ci_pending_conflict_with_a_queued_run_starts_a_conflict_coder(self):
        self.assert_dirty_draft_with_a_run_starts_a_conflict_coder(status="queued", conclusion=None)

    def test_ci_pending_conflict_with_a_green_run_starts_a_conflict_coder(self):
        self.assert_dirty_draft_with_a_run_starts_a_conflict_coder(conclusion="success")

    def test_a_failed_conflict_preview_holds_a_green_run_until_a_retry(self):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs(run(self.reviewed, conclusion="success"))
        with patch("fleet.github.landing.LandingGit.fetch_base", side_effect=GitHubError("fetch failed")):
            self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_pending", []))
        self.check()
        [coder] = self.coders()
        self.assertIn(f"Merge base {self.base}", coder["brief"])

    def test_a_conflict_without_a_pull_request_or_a_run_starts_no_coder(self):
        self.conflict()
        self.push(self.reviewed)
        self.runs()
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_pending", []))

    def test_a_conflict_with_a_pull_request_for_another_base_starts_no_coder(self):
        self.conflict()
        self.draft("DIRTY")
        self.pr["baseRefName"] = "wrong-base"
        self.push(self.reviewed)
        self.runs()
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_pending", []))

    def test_a_conflict_with_a_stale_pull_request_head_starts_no_coder(self):
        self.conflict()
        self.draft("DIRTY")
        self.pr["headRefOid"] = "2" * 40
        self.push(self.reviewed)
        self.runs(run(self.reviewed, conclusion="success"))
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_pending", []))

    def queue_conflict(self):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET ci_rounds = 2")
        with patch("fleet.loop.run.dispatch.dispatch_seat", return_value="waiting: no seat"):
            self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_failed", []))

    def assert_queued_conflict_starts_no_coder(self):
        self.check()
        self.check()
        self.assertEqual((self.coders(), self.leases()), ([], []))
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_pending", 2))

    def advance_base(self, body):
        self.command("switch", "main")
        self.commit_file("shared.txt", body)
        self.command("push", "origin", "main")
        self.command("switch", BRANCH)

    def test_a_queued_conflict_whose_pull_request_closed_starts_no_coder(self):
        self.queue_conflict()
        self.pr = None
        self.assert_queued_conflict_starts_no_coder()

    def test_a_queued_conflict_whose_pull_request_changed_base_starts_no_coder(self):
        self.queue_conflict()
        self.pr["baseRefName"] = "wrong-base"
        self.assert_queued_conflict_starts_no_coder()

    def test_a_queued_conflict_that_the_base_resolved_starts_no_coder(self):
        self.queue_conflict()
        self.advance_base("task edits the same line\n")
        self.assert_queued_conflict_starts_no_coder()

    def test_a_queued_conflict_the_base_resolved_reaches_review_with_a_green_run(self):
        self.queue_conflict()
        self.advance_base("task edits the same line\n")
        self.runs(run(self.reviewed, conclusion="success"))
        for _ in range(3):
            self.check()
        self.assertEqual(self.coders(), [])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("reviewing", 2))

    def test_a_queued_conflict_starts_its_coder_with_the_current_base_and_paths(self):
        self.queue_conflict()
        self.advance_base("a newer base edit\n")
        newer = self.command("rev-parse", "main")
        self.check()
        [coder] = self.coders()
        self.assertIn(newer, coder["brief"])
        self.assertNotIn(self.base, coder["brief"])

    def wake_parked_conflict(self):
        original = self.make_parkable()
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        with patch("fleet.loop.run.parking.deliver", return_value="held") as deliver:
            for _ in range(4):
                self.check()
        return original, deliver.call_args.args[2]

    def mails(self):
        return [fields for verb, fields in self.orcas["mac"].calls if verb == "send_mail"]

    def test_a_parked_conflict_wake_whose_conflict_was_resolved_is_cancelled_and_retired(self):
        original, parked = self.wake_parked_conflict()
        self.advance_base("task edits the same line\n")
        self.assertIn("cancelled", parking.deliver(self.loop, self.project, parked))
        self.assertEqual((self.mails(), self.leases()), ([], []))
        self.assertIn(("close_terminal", {"terminal": original.terminal}), self.orcas["mac"].calls)
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_pending", 0))

    def test_a_parked_conflict_wake_whose_pull_request_closed_is_cancelled(self):
        _, parked = self.wake_parked_conflict()
        self.pr = None
        self.assertIn("cancelled", parking.deliver(self.loop, self.project, parked))
        self.assertEqual((self.mails(), self.leases(), self.ticket().state), ([], [], "ci_pending"))

    def test_a_parked_conflict_wake_carries_the_current_base_and_paths(self):
        _, parked = self.wake_parked_conflict()
        self.advance_base("a newer base edit\n")
        newer = self.command("rev-parse", "main")
        parking.deliver(self.loop, self.project, parked)
        [mail] = self.mails()
        self.assertIn(newer, mail["body"])
        self.assertNotIn(self.base, mail["body"])

    def test_a_queued_conflict_starts_its_coder_when_a_seat_is_free(self):
        self.queue_conflict()
        self.check()
        [coder] = self.coders()
        self.assertIn("shared.txt", coder["brief"])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("coding", 2))

    def test_a_read_that_outlives_its_check_assigns_no_seat(self):
        dispatch = Mock()
        self.loop._seats = []
        with patch("fleet.loop.run.rounds.reconcile_round", return_value="conflict"):
            advance_unleased(self.loop, self.project, None, False, dispatch, [])
            dispatch.assert_not_called()
            advance_unleased(self.loop, self.project, None, False, dispatch, self.loop._seats)
        dispatch.assert_called_once_with()

    def test_push_recovers_a_prepared_merge_despite_finder_files(self):
        self.review_push()
        with open_project(self.project.database) as store:
            self.assertTrue(store.enter_landing(self.ticket(), "push", base=self.base))
        self.command("merge", "--no-edit", "--no-ff", self.base)
        prepared = self.command("rev-parse", "HEAD")
        self.finder_files()
        self.check()
        self.assertEqual((self.ticket().state, self.ticket().head_sha), ("landing", prepared))

    def test_landing_keeps_finder_files_in_a_checkout_on_another_branch(self):
        self.review_push()
        self.check()
        self.assertEqual(self.ticket().state, "landing")
        self.command("switch", "-c", "elsewhere")
        self.finder_files()
        self.check()
        self.assertTrue((self.worktree / ".DS_Store").exists())
        self.assertTrue((self.worktree / "web" / ".DS_Store").exists())
        self.assertEqual(self.remote_sha(), self.reviewed)

    def test_ci_pending_without_a_conflict_keeps_waiting_for_its_task_run(self):
        self.push(self.reviewed)
        self.runs()
        self.check()
        self.check()
        self.assertEqual((self.ticket().state, self.coders()), ("ci_pending", []))
