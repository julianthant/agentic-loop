import io
import json
from contextlib import redirect_stderr
from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run.inputs import TrackingError
from fleet.store import LeaseSession, open_project
from fleet.post_signature import signed
from fleet.store.tickets import RoundConflict
from fleet.tracking.api import holds
from tests.cli.controls_support import OPUS, REPO, ControlsCase

REQUEUED = [(7, "step", "Waiting for operator availability"), (7, "stage", "Queued"), (7, "agent", None),
            (7, "status", "Todo")]
BASE = ("release", "7", "--reason", "Waiting for operator availability")
ARGS = (*BASE, "--request", "orchestrator-7")


class ReleaseTest(ControlsCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("fleet.cli.release.write_card", self.fenced_write))

    def fenced_write(self, tracking, repo, number, field, value, operation):
        card = next(row for row in tracking.rows if row["number"] == number)["card"]
        try:
            holds._unclaimed(lambda: open_project(self.database), number, operation, card)
        except holds.Claimed:
            return True
        tracking.write_card(repo, number, field, value)
        return False

    def test_release_keeps_operator_holds_and_open_blockers_visible(self):
        ticket = self.tracking.rows[0]
        ticket["blocked_by"] = [{"number": 8, "state": "OPEN"}]
        for label, expected in (("held", "Held"), ("later", "Held"), (None, "Blocked")):
            ticket["labels"] = [{"name": label}] if label else []
            self.assertEqual(self.fleet(*BASE, "--request", f"release-{label}")[0], 0)
            self.assertEqual(self.tracking.cards[-1], (7, "status", expected))

    def test_release_requeues_a_held_card_whose_sessions_already_ended(self):
        with patch("fleet.cli.release.GitHub", autospec=True) as github:
            code, out, error = self.fleet(*ARGS)
            self.assertEqual((code, error, json.loads(out)["released"]), (0, "", []))
            self.assertEqual(self.fleet(*ARGS)[0], 0)
        github.return_value.comment.assert_not_called()
        self.assertEqual(self.tracking.cards, REQUEUED)

    def test_explicit_release_discards_the_saved_round_during_coding_and_before_retry(self):
        for coding in (True, False):
            with self.subTest(coding=coding):
                self.assertEqual(self.fleet("start", "7")[0], 0)
                [coder] = self.leases()
                with open_project(self.database) as store:
                    store.complete_round(REPO, 7, dispatch=coder.session.dispatch, terminal=coder.session.terminal,
                                         branch="task/a", worktree="/saved", pushed=("a" if coding else "b") * 40)
                    store.settle_round_ci(store.ticket_round(REPO, 7), "ci_failed", notes="failed job")
                    if coding:
                        store.open_round_lease(store.ticket_round(REPO, 7),
                                               replace(coder.session, dispatch="retry", terminal="retry-pane"),
                                               managed=False, base="a" * 40)
                def handoff_during_release(*_args, by):
                    with open_project(self.database) as store, self.assertRaisesRegex(RoundConflict, "being released"):
                        store.complete_round(REPO, 7, dispatch="retry", terminal="retry-pane",
                                             branch="task/a", worktree="/saved", pushed="c" * 40)

                with patch("fleet.cli.release.GitHub", autospec=True) as github:
                    github.return_value.comment.side_effect = handoff_during_release
                    self.assertEqual(self.fleet(*BASE, "--request", f"round-{coding}")[0], 0)
                with open_project(self.database) as store:
                    self.assertIsNone(store.ticket_round(REPO, 7))
                self.assertEqual(self.leases(), [])
                self.assertEqual(self.tracking.rows[0]["card"]["status"]["name"], "Todo")

    def test_a_retry_finishes_the_card_after_a_failed_write(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        written = self.tracking.write_card

        def fail_stage_once(repo, number, field, value):
            if field == "stage" and not getattr(self, "failed", False):
                self.failed = True
                raise TrackingError("tracking API unavailable")
            written(repo, number, field, value)

        with patch("fleet.cli.release.GitHub", autospec=True) as github, \
                patch.object(self.tracking, "write_card", fail_stage_once):
            self.assertNotEqual(self.fleet(*ARGS)[0], 0)
            self.assertEqual(self.leases(), [])
            self.assertEqual(self.fleet(*ARGS)[0], 0)
            github.return_value.comment.assert_called_once()
        self.assertEqual(self.tracking.cards[-4:], REQUEUED)
    def test_manual_release_requeues_the_ticket_closes_both_roles_and_posts_the_reason(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        with open_project(self.database) as store:
            store.open_lease(7, "reviewer", repository=REPO, stage="Reviewing",
                             session=LeaseSession("review-dispatch", "review-pane", "mac", "acct-claude",
                                                  OPUS, "normal"))
        with patch("fleet.cli.release.GitHub", autospec=True) as github:
            code, out, error = self.fleet(*ARGS)
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(out)["released"], ["coder", "reviewer"])
            self.assertEqual(self.fleet(*ARGS)[0], 0)
            github.return_value.comment.assert_called_once()
            self.assertTrue(github.return_value.comment.call_args.args[2].startswith(
                "Fleet release: Waiting for operator availability\n\n<!-- fleet-release "))
            self.assertEqual(github.return_value.comment.call_args.kwargs, {"by": "Posted by Fleet"})
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.live_workers(), [])
        self.assertIn(("stop_worker", {"dispatch": "review-dispatch", "terminal": "review-pane"}), self.orca.calls)
        self.assertEqual(self.tracking.cards[-4:], REQUEUED)

    def test_release_removes_a_loop_review_attempt_in_any_phase(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        for phase in ("claimed", "starting", "bound"):
            with self.subTest(phase=phase):
                with open_project(self.database) as store, store._transaction(immediate=True):
                    store._connection.execute(
                        "INSERT INTO review_attempts (issue, sha, request, owner, expected, phase) "
                        "VALUES (7, 'abc', 'r1', 'loop', 'dead-dispatch', ?)", (phase,))
                with patch("fleet.cli.release.GitHub", autospec=True):
                    code, _, error = self.fleet(*BASE, "--request", f"release-{phase}")
                self.assertEqual((code, error), (0, ""))
                with open_project(self.database) as store:
                    self.assertIsNone(store.review_attempt(7))

    def posting(self):
        github = self.enterContext(patch("fleet.cli.release.GitHub", autospec=True))
        issue = self.tracking.rows[0]
        issue["comments"] = []
        github.return_value.comment.side_effect = lambda repo, number, body, by: issue["comments"].append({"body": signed(body, by)})
        return github.return_value.comment

    def test_a_cleanup_failure_after_the_comment_resumes_in_a_fresh_command_without_a_second_comment(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [coder] = self.leases()
        comment = self.posting()
        self.orca.fail_next("stop_worker")
        self.assertNotEqual(self.fleet(*ARGS)[0], 0)
        self.assertEqual([lease.session for lease in self.leases()], [coder.session])
        self.assertNotIn((7, "status", "Todo"), self.tracking.cards)

        code, out, error = self.fleet("release", "7", "--reason", "A different reason", "--request", "orchestrator-7")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(out)["released"], ["coder"])
        self.assertEqual(comment.call_count, 1)
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.tracking.cards[-4:], REQUEUED)
        with open_project(self.database) as store:
            self.assertIsNone(store.release_operation(7))

    def test_a_comment_whose_reply_was_lost_is_found_by_its_marker(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        comment = self.posting()
        landed = comment.side_effect

        def lost(*args, by):
            landed(*args, by=by)
            raise OSError("connection reset")

        comment.side_effect = lost
        self.assertNotEqual(self.fleet(*ARGS)[0], 0)
        comment.side_effect = landed
        self.assertEqual(self.fleet(*ARGS)[0], 0)
        self.assertEqual(len(self.tracking.rows[0]["comments"]), 1)
        self.assertEqual(self.leases(), [])

    def test_a_release_after_launch_clears_the_launched_route_from_the_card(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.assertFalse(self.tracking.rows[0]["card"]["agent"]["text"].startswith("claim "))
        self.posting()
        self.assertEqual(self.fleet(*ARGS)[0], 0)
        self.assertEqual(self.tracking.cards[-4:], REQUEUED)
        self.assertIsNone(self.tracking.rows[0]["card"]["agent"])

    def test_a_lost_todo_reply_then_a_fresh_claimant_keeps_the_new_lease_and_its_card(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        comment = self.posting()
        write = self.tracking.write_card

        def lost_todo(repo, number, field, value):
            write(repo, number, field, value)
            if field == "status":
                raise OSError("reply lost")

        self.tracking.write_card = lost_todo
        self.assertNotEqual(self.fleet(*ARGS)[0], 0)
        self.tracking.write_card = write
        self.assertEqual(self.leases(), [])
        claimant = LeaseSession("fresh-dispatch", "fresh-pane", "mac", "acct-claude", OPUS, "normal")
        with open_project(self.database) as store:
            store.open_lease(7, "coder", repository=REPO, stage="Coding", session=claimant)
            store.open_question("msg_fresh", "fresh-dispatch")
            store.begin_link(7, "msg_fresh")
            store.settle_hold(7, "msg_fresh", True)
        self.tracking.write_card(REPO, 7, "stage", "Coding")
        writes = len(self.tracking.cards)

        self.assertEqual(self.fleet(*ARGS)[0], 0)
        self.assertEqual([lease.session for lease in self.leases()], [claimant])
        self.assertEqual(len(self.tracking.cards), writes)
        self.assertEqual(comment.call_count, 1)
        self.assertNotIn(("stop_worker", {"dispatch": "fresh-dispatch", "terminal": "fresh-pane"}), self.orca.calls)
        with open_project(self.database) as store:
            self.assertEqual((store.question_holds(), store.release_operation(7)), ({7: "coder"}, None))

    def test_a_new_release_after_a_finished_one_posts_again_even_with_the_same_reason(self):
        comment = self.posting()
        for request in ("first", "second"):
            self.assertEqual(self.fleet("start", "7")[0], 0)
            self.tracking.rows[0]["card"]["status"] = {"name": "In Progress"}
            self.assertEqual(self.fleet(*BASE, "--request", request)[0], 0)
        self.assertEqual(comment.call_count, 2)
        self.assertEqual(len({call.args[2] for call in comment.call_args_list}), 2)

    def test_a_lost_result_after_a_finished_release_is_answered_from_its_receipt(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        comment = self.posting()
        request = ("release", "7", "--reason", "Operator away", "--request", "orchestrator-7-1")
        code, out, _ = self.fleet(*request)
        self.assertEqual(code, 0)
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [replacement] = self.leases()
        writes = len(self.tracking.cards)
        code, again, _ = self.fleet(*request)
        self.assertEqual((code, json.loads(again)), (0, json.loads(out)))
        self.assertEqual([lease.session for lease in self.leases()], [replacement.session])
        self.assertEqual((comment.call_count, len(self.tracking.cards)), (1, writes))
        self.assertEqual(self.fleet("release", "7", "--reason", "Operator away", "--request", "orchestrator-7-2")[0], 0)
        self.assertEqual((self.leases(), comment.call_count), ([], 2))
        self.assertNotEqual(self.fleet("release", "8", "--reason", "x", "--request", "orchestrator-7-1")[0], 0)

    def test_an_unfinished_release_is_resumed_only_under_its_own_request(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        self.posting()
        self.orca.fail_next("stop_worker")
        self.assertNotEqual(self.fleet(*BASE, "--request", "first")[0], 0)
        code, _, error = self.fleet(*BASE, "--request", "second")
        self.assertNotEqual(code, 0)
        self.assertIn("--request first", error)
        self.assertEqual(self.fleet(*BASE, "--request", "first")[0], 0)
        self.assertEqual(self.tracking.cards[-4:], REQUEUED)

    def test_the_original_coders_leftover_claim_is_cancelled_before_the_card_is_requeued(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [first] = self.starts()
        [original] = self.leases()
        [claim] = [value for number, field, value in self.tracking.cards if field == "agent" and value.startswith("claim ")]
        self.tracking.write_card(REPO, 7, "agent", claim)
        self.posting()
        self.assertEqual(self.fleet(*ARGS)[0], 0)
        self.assertEqual(self.leases(), [])
        self.assertEqual(self.tracking.cards[-4:], REQUEUED)
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [_, second] = self.starts()
        self.assertNotEqual(second["request"], first["request"])
        [lease] = self.leases()
        self.assertNotEqual(lease.session.dispatch, original.session.dispatch)

    def test_a_release_without_a_request_id_does_nothing(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        comment = self.posting()
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.fleet(*BASE)
        self.assertEqual((len(self.leases()), comment.call_count), (1, 0))

    def test_a_finished_receipt_replays_after_the_issue_closes_or_tracking_is_down(self):
        self.posting()
        self.assertEqual(self.fleet(*ARGS)[0], 0)
        self.tracking.rows[0]["state"] = "closed"
        self.tracking.issues = lambda repo: (_ for _ in ()).throw(TrackingError("tracking API unavailable"))
        code, out, _ = self.fleet(*ARGS)
        self.assertEqual((code, json.loads(out)["operation"]), (0, "orchestrator-7"))
