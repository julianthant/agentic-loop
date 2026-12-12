import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fleet.cli.release import release_ticket
from fleet.github.client import GitHubError
from fleet.loop.run import parking, rounds
from fleet.loop.run.conflicts import conflict_notes
from fleet.loop.run.custody import saved_intent
from fleet.loop.run.reviews import advance_unleased
from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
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

    def assert_conflict_kept(self, rounds_before=0):
        state = self.ticket()
        self.assertEqual((state.state, state.blocked, state.ci_rounds), ("ci_failed", rounds.BASE_CONFLICT, rounds_before))
        self.assertTrue(rounds.conflicted(state))
        self.assertIn("Merge base", state.notes)

    def test_an_expired_parked_conflict_wake_keeps_the_conflict(self):
        _, parked = self.wake_parked_conflict()
        self.clock.now += 24 * 3600
        self.assertIn("parking window elapsed", parking.deliver(self.loop, self.project, parked))
        self.assertEqual(self.leases(), [])
        self.assert_conflict_kept()

    def test_a_gone_terminal_keeps_the_parked_conflict(self):
        _, parked = self.wake_parked_conflict()
        gone = OrcaError("gone", code=next(iter(TERMINAL_GONE)))
        with patch.object(self.orcas["mac"], "send_mail", side_effect=gone):
            self.assertIn("terminal gone", parking.deliver(self.loop, self.project, parked))
        self.assert_conflict_kept()

    def test_an_interrupted_cancellation_keeps_the_wake_and_then_retires_the_conflict(self):
        _, parked = self.wake_parked_conflict()
        self.pr = None
        refusal = OrcaError("interrupted before close")
        refusal.refused = True
        with patch.object(self.orcas["mac"], "close_terminal", side_effect=refusal):
            with self.assertRaises(OrcaError):
                parking.deliver(self.loop, self.project, parked)
        self.assertEqual(self.ticket().state, "coding")
        self.assertEqual(len(self.leases()), 1)
        self.assertIn("cancelled", parking.deliver(self.loop, self.project, parked))
        self.assertEqual((self.leases(), self.ticket().state, self.ticket().notes), ([], "ci_pending", None))

    def test_a_lost_cancellation_reply_keeps_the_wake_without_another_close(self):
        original, parked = self.wake_parked_conflict()
        self.pr = None
        with patch.object(self.orcas["mac"], "close_terminal", side_effect=OrcaError("reply lost")) as close:
            with self.assertRaisesRegex(OrcaError, "reply lost"):
                parking.deliver(self.loop, self.project, parked)
            with self.assertRaisesRegex(OrcaError, "operator release"):
                parking.deliver(self.loop, self.project, parked)
            close.assert_called_once_with(original.terminal)
        self.assertEqual(self.ticket().state, "coding")
        self.assertEqual([lease.session for lease in self.leases()], [original])

        orca = self.orcas["mac"]
        context = SimpleNamespace(project=self.project, accounts=self.accounts, machine=self.loop.machine,
                                  tracking=self.tracking, orca=lambda host: self.orcas[host])
        with (patch("fleet.cli.release.write_card", return_value=False), patch("fleet.cli.release.GitHub"),
              patch.object(orca, "stop_worker") as stop, patch.object(orca, "close_terminal") as retry):
            self.assertEqual(release_ticket(context, 1, "acknowledged", "release-held")["released"], ["coder"])
            retry.assert_not_called()
            stop.assert_not_called()
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])
        with open_project(self.project.database) as store:
            self.assertTrue(store.release_receipt("release-held")["finished"])
            self.assertIsNone(store.parked_coder(1))

    def test_a_delivered_wake_is_not_cancelled_when_the_pull_request_changes(self):
        original, parked = self.wake_parked_conflict()
        self.orcas["mac"].sent[parked.wake_request] = "msg_sent_1"
        self.pr = None
        self.assertIn("woke", parking.deliver(self.loop, self.project, parked))
        self.assertNotIn(("close_terminal", {"terminal": original.terminal}), self.orcas["mac"].calls)
        self.assertEqual([lease.session for lease in self.leases()], [original])
        self.assertEqual(self.ticket().state, "coding")

    def test_an_issued_cold_launch_is_not_retired_when_the_pull_request_changes(self):
        self.queue_conflict()
        self.orcas["mac"].sent[rounds.request_key(self.ticket())] = "msg_launch_1"
        self.pr = None
        self.check()
        self.assertNotEqual(self.ticket().state, "ci_pending")
        self.assertEqual(self.leases(), [])
        self.assertIsNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))

    def test_a_saved_reservation_and_a_failed_preparation_starts_no_conflict_round_when_the_pull_request_closes(self):
        self.queue_conflict()
        with patch("fleet.loop.run.actions.worktree_head", side_effect=RuntimeError("preparation failed")):
            self.check()
        request = rounds.request_key(self.ticket())
        self.assertIs(saved_intent(self.accounts, request)["prepare_base"], True)
        self.assertEqual(self.leases(), [])
        started = len(self.starts())
        self.pr = None
        self.clock.now += 61
        self.check()
        self.assertEqual(len(self.starts()), started)
        self.assertEqual(self.leases(), [])
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds), ("ci_pending", 2))
        self.assertIsNone(saved_intent(self.accounts, rounds.request_key(self.ticket())))

    def test_a_reservation_saved_before_acceptance_stays_in_custody_when_the_pull_request_changes_base(self):
        self.queue_conflict()

        def stop_before_accept(*, before_start, **fields):
            before_start()
            raise RuntimeError("stopped before Orca accepted the launch")

        with patch.object(self.orcas["mac"], "start_worker", stop_before_accept):
            self.check()
        intent = saved_intent(self.accounts, rounds.request_key(self.ticket()))
        self.assertIs(intent["prepare_base"], False)
        self.assertEqual(self.leases(), [])
        started = len(self.starts())
        self.pr["baseRefName"] = "wrong-base"
        self.clock.now += 61
        self.check()
        self.assertEqual(len(self.starts()), started)
        self.assertEqual(self.leases(), [])
        self.assertNotEqual(self.ticket().state, "ci_pending")
        self.assertEqual(self.ticket().ci_rounds, 2)
        self.assertIs(saved_intent(self.accounts, rounds.request_key(self.ticket()))["prepare_base"], False)

    def test_a_base_that_moves_during_the_fetch_is_previewed_at_its_current_head(self):
        self.queue_conflict()
        self.advance_base("task edits the same line\n")
        with patch("fleet.loop.run.landing.base_head", side_effect=[self.base, self.command("rev-parse", "main")] * 2):
            self.assertIsNone(conflict_notes(self.loop, self.project, self.ticket()))
        self.advance_base("a newer base edit\n")
        newer = self.command("rev-parse", "main")
        with patch("fleet.loop.run.landing.base_head", side_effect=[self.base, newer]):
            self.assertIn(newer, conflict_notes(self.loop, self.project, self.ticket()))

    def test_a_base_that_keeps_moving_during_the_fetch_defers_the_preview(self):
        self.queue_conflict()
        self.advance_base("a newer base edit\n")
        with patch("fleet.loop.run.landing.base_head", return_value=self.base), self.assertRaises(GitHubError):
            conflict_notes(self.loop, self.project, self.ticket())

    def test_an_admitted_failure_survives_conflict_routing_and_retirement(self):
        self.conflict()
        self.draft("DIRTY")
        self.push(self.reviewed)
        self.runs()
        failure = json.dumps({"head": self.reviewed, "base": "main", "pulls": [], "run": [101, 1], "admitted": True})
        with open_project(self.project.database) as store, store._transaction(immediate=True):
            store._connection.execute("UPDATE tickets SET ci_rounds = 2, failure = ?", (failure,))
        with patch("fleet.loop.run.dispatch.dispatch_seat", return_value="waiting: no seat"):
            self.check()
        self.assertEqual(self.ticket().failure, failure)
        self.advance_base("task edits the same line\n")
        self.runs(run(self.reviewed, number=101, run_attempt=1))
        for _ in range(3):
            self.check()
        self.assertEqual((self.ticket().state, self.ticket().ci_rounds, self.ticket().failure), ("ci_pending", 2, failure))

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
