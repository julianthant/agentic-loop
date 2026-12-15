from unittest.mock import DEFAULT, patch

from fleet.loop.mail import intake_mail
from fleet.loop.run.custody import worker_start_key
from fleet.loop.run.log import action_line
from fleet.orca import OrcaError
from fleet.store import DecisionsStore, ProjectStore, events, open_project, seats
from fleet.store.accounts import AccountsStoreError

from .support import LoopCase, row
from .test_harness import shown
from .test_run import HangingOrca


class ExitedCoderRestartTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = [row(status="In Progress")]
        self.orca = self.orcas["mac"]

    @staticmethod
    def restarts(result):
        return [action["state"] for action in result["actions"] if action["kind"] == "restart"]

    def test_confirmed_exit_replaces_a_recent_coder_in_one_check(self):
        self.open_lease(age=60)
        [old] = self.leases()
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(old.issue, old.role, dispatch=old.session.dispatch, terminal=old.session.terminal,
                               event={"kind": "prompt", "model": "gpt-sol", "session_id": "old"})
        self.orca.harness[old.session.dispatch] = {"worker": {"state": "stopped"}}
        events.confirm_exit(self.project.database, old.session.dispatch, self.clock.now)

        self.check()

        [worker] = self.orca.workers
        [new] = self.leases()
        self.assertEqual(new.session.dispatch, worker["dispatchId"])
        self.assertNotEqual(new.session.dispatch, old.session.dispatch)
        self.assertEqual(new.restarts, 1)

    def test_a_live_replacement_blocks_the_same_automatic_restart_after_transfer_fails(self):
        self.open_lease(age=16 * 60)
        with patch.object(ProjectStore, "restart_session", side_effect=OrcaError("transfer interrupted")):
            self.check()
        [worker] = self.orca.workers
        self.orca.harness[worker["dispatchId"]] = {"worker": {"state": "ready"}}
        [request] = self.orca.starts
        self.clock.now += 61
        with patch.object(self.orca, "start_worker", wraps=self.orca.start_worker) as launch:
            result = self.check()
            launch.assert_not_called()
        [hold] = result["uncertain_replacements"]
        self.assertEqual(hold["request"], request)
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertEqual(worker["state"], "ready")

    def test_worktree_failure_retrying_a_full_seat_leaves_the_incumbent_running(self):
        self.open_lease(age=16 * 60)
        with (patch.object(self.accounts, "admit", return_value=(None, "no free sessions")) as admit,
              patch.object(self.orca, "ensure_worktree", side_effect=["/worktree", OrcaError("setup failed")]) as ensure):
            self.check()
        admit.assert_called_once()
        self.assertEqual(ensure.call_count, 2)
        self.assertFalse(any(name == "stop_worker" for name, _ in self.orca.calls))
        self.assertEqual(self.orca.workers, [])
        states = self.restarts(self.check())
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_1"))
        self.assertTrue(any("setup failed" in state for state in states), states)
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])

    def test_repeated_full_seat_refusals_show_one_loop_decision_without_stopping(self):
        self.open_lease(age=16 * 60)
        with patch.object(self.accounts, "admit", return_value=(None, "no free sessions")):
            self.check()
            self.check()
            [flag] = self.check()["decisions"]
        self.assertEqual(flag["issue"], 1)
        self.assertIn("no free sessions", flag["reason"])
        self.assertFalse(any(name == "stop_worker" for name, _ in self.orca.calls))
        self.assertEqual(self.orca.workers, [])

    def test_post_fence_refusal_surfaces_once_and_the_loop_restarts_one_coder(self):
        self.open_lease(age=16 * 60)

        def refuse(**fields):
            fields["before_start"]()
            self.assertEqual(self.orca.harness["ctx_old_1"]["worker"]["state"], "stopped")
            error = OrcaError("successor refused")
            error.refused = True
            raise error

        with patch.object(self.orca, "start_worker", refuse):
            self.check()
        self.assertTrue(self.leases()[0].exited)
        [flag] = self.check()["decisions"]
        self.assertEqual(flag["issue"], 1)
        self.assertIn("successor refused", flag["reason"])
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])
        self.assertEqual(self.check()["decisions"], [])

    def test_the_loop_reports_a_coder_it_stopped_without_starting_a_successor(self):
        self.open_lease(age=16 * 60)
        with patch("fleet.loop.run.actions.worktree_head", side_effect=OrcaError("setup failed")):
            self.check()
        self.assertTrue(self.leases()[0].exited)
        [failure] = [action for action in self.check()["actions"]
                     if action["kind"] == "restart" and action["state"].startswith("failed: ")]
        note = "the incumbent session is stopped and no successor started; the loop restarts the ticket"
        self.assertEqual(failure["state"], f"failed: OrcaError: setup failed; {note}")
        self.assertTrue(action_line(failure).endswith(f"failed: OrcaError: message omitted; {note}"))

    def test_full_seat_retry_keeps_custody_if_transfer_fails_after_admission(self):
        self.open_lease(age=16 * 60)
        with (patch.object(self.accounts, "admit", wraps=self.accounts.admit,
                           side_effect=[(None, "no free sessions"), DEFAULT]) as admit,
              patch.object(ProjectStore, "restart_session", side_effect=OSError("transfer failed"))):
            self.check()
        self.assertEqual(admit.call_count, 2)
        [request] = self.orca.starts
        self.assertIsNotNone(self.accounts.check_state(worker_start_key(request))["result"])
        with open_project(self.project.database) as store:
            self.assertEqual(store.replacement_request("ctx_old_1"), request)

    def test_custody_lookup_failures_keep_holds_visible_and_allow_another_restart(self):
        self.tracking.rows = [row(issue, status="In Progress") for issue in (1, 2, 3)]
        for issue in (1, 2, 3):
            self.open_lease(issue=issue, age=16 * 60 if issue == 3 else 60)
        with open_project(self.project.database) as store:
            for issue in (1, 2):
                store.reserve_replacement(issue, "coder", f"held-{issue}")
        read = self.accounts.check_state

        def unavailable(kind):
            if kind in (seats.refusal_kind("held-1"), worker_start_key("held-2")):
                raise AccountsStoreError("private accounts error")
            return read(kind)

        with patch.object(self.accounts, "check_state", unavailable):
            result = self.check()
        self.assertEqual(read("loop")["result"], result)
        self.assertEqual([(hold["issue"], hold["request"], hold["host"], hold["reason"])
                          for hold in result["uncertain_replacements"]],
                         [(issue, f"held-{issue}", "mac", "replacement accounts lookup failed") for issue in (1, 2)])
        with open_project(self.project.database) as store:
            for issue in (1, 2):
                self.assertEqual(store.replacement_request(f"ctx_old_{issue}"), f"held-{issue}")
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[2].session.dispatch, worker["dispatchId"])

    def test_failed_restart_reports_its_error_and_retries_next_check(self):
        self.open_lease(age=16 * 60)
        self.orca.fail_next("ensure_worktree")
        self.check()
        self.assertEqual(self.orca.workers, [])
        states = self.restarts(self.check())
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_1"))

        self.assertTrue(any(state.startswith("failed: ") and "ensure_worktree failed" in state
                            for state in states), states)
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])

    def test_restart_recovers_a_mismatched_inbox_read_after_two_skips_on_one_lease(self):
        self.open_lease(age=16 * 60)
        [old] = self.leases()
        decisions = DecisionsStore(self.accounts.path)
        stale = decisions.read_request("mail-from-previous-run")
        read_mail = self.orca.read_mail

        def read(*, request):
            if request == stale:
                raise OrcaError("request belongs to a previous run", code="request_mismatch")
            return read_mail(request=request)

        batch = [{"id": "old-status", "type": "status"}]
        with (patch.object(self.orca, "read_mail", side_effect=read),
              patch.object(self.orca, "mail_receipt") as receipt):
            def set_receipt(count, acknowledged):
                receipt.return_value = {"state": "completed", "method": "orchestration.check",
                                        "receipt": {"deliveryAcknowledged": acknowledged, "count": count,
                                                    "messages": batch}}

            set_receipt(1, False)
            self.check()
            self.assertEqual(decisions.list_decisions(), [])
            self.assertFalse(self.orca.reads)
            set_receipt(2, True)
            states = self.restarts(self.check())
            self.assertIn("skipped: inbox read could not be confirmed", states)
            self.assertEqual(self.leases()[0].session, old.session)
            self.assertEqual(self.leases()[0].updated_at, old.updated_at)
            self.assertEqual(self.orca.workers, [])
            self.assertFalse(self.orca.reads)
            [flag] = decisions.list_decisions()
            self.assertIn("inbox read could not be confirmed", flag.subject)

            set_receipt(1, True)
            observed = self.check()
            self.assertTrue(any(flag["issue"] == old.issue and "inbox read" in flag["reason"]
                                for flag in observed["decisions"]))

        self.assertIn("started; coders codex 0", self.restarts(self.check()))
        [worker] = self.orca.workers
        self.assertEqual(self.leases()[0].session.dispatch, worker["dispatchId"])
        self.assertTrue(any("mail old-status" in line for line in self.logs))
        self.assertTrue(self.orca.reads)
        self.assertEqual(decisions.list_decisions(), [])

    def _restart_inbox_after_stale_receipt(self, fresh_fails):
        decisions = DecisionsStore(self.accounts.path)
        stale = decisions.read_request("mail-from-previous-run")
        question = {"id": "worker-question", "type": "question", "from_handle": "term_worker", "body": "Proceed?"}
        self.orca.inbox = [question]
        read_mail = self.orca.read_mail

        def read(*, request):
            if request == stale:
                raise OrcaError("request belongs to a previous run", code="request_mismatch")
            if fresh_fails:
                raise OrcaError("down", code="timeout")
            return read_mail(request=request)

        receipt = {"state": "completed", "method": "orchestration.check",
                   "receipt": {"count": 1, "messages": [{"id": "old-status", "type": "status"}],
                               "deliveryAcknowledged": True}}
        with (patch.object(self.orca, "read_mail", side_effect=read),
              patch.object(self.orca, "mail_receipt", return_value=receipt)):
            return intake_mail(self.orca, decisions, self.logs.append, recovery=True), decisions

    def test_a_valid_stale_receipt_is_followed_by_a_fresh_read_in_the_same_restart_attempt(self):
        read, decisions = self._restart_inbox_after_stale_receipt(False)
        self.assertEqual(read, 2)
        self.assertEqual({message["id"] for message in decisions.journaled()}, {"old-status", "worker-question"})

    def test_a_valid_stale_receipt_with_a_failed_fresh_read_fails_closed(self):
        read, decisions = self._restart_inbox_after_stale_receipt(True)
        self.assertIsNone(read)
        self.assertEqual([message["id"] for message in decisions.journaled()], ["old-status"])

    def test_restart_keeps_the_question_hold_from_a_recovered_inbox(self):
        self.open_lease(age=16 * 60)
        [old] = self.leases()
        decisions = DecisionsStore(self.accounts.path)
        stale = decisions.read_request("mail-from-previous-run")
        self.orca.inbox = [{"id": "worker-question", "type": "question", "from_handle": old.session.terminal,
                            "subject": "May I proceed?", "body": "Please confirm."}]
        read_mail = self.orca.read_mail

        def read(*, request):
            if request == stale:
                raise OrcaError("request belongs to a previous run", code="request_mismatch")
            return read_mail(request=request)

        with (patch.object(self.orca, "read_mail", side_effect=read),
              patch.object(self.orca, "mail_receipt", return_value={
                  "state": "completed", "method": "orchestration.check", "receipt": {"count": 0, "messages": []},
              })):
            self.check()
            self.check()

        [question] = decisions.list_decisions()
        self.assertEqual((question.message_id, question.kind), ("worker-question", "question"))
        self.assertEqual(self.leases()[0].session, old.session)
        self.assertEqual(self.orca.workers, [])

    def test_restart_reports_started_only_after_a_launch_receipt(self):
        self.open_lease(age=16 * 60)
        orca = self.loop.orcas["mac"] = HangingOrca()
        orca.lease_terminals = {"ctx_old_1": "term_old_1"}
        self.addCleanup(orca.release.set)

        self.assertEqual(self.restarts(self.loop.check()), ["queued"])
        self.assertEqual(self.restarts(self.loop.check()), ["running"])
        self.assertEqual(orca.starts, {})

        orca.release.set()
        self.jobs.wait(5)
        self.assertEqual(self.restarts(self.check()), ["started; coders codex 0"])
        [receipt] = orca.starts.values()
        self.assertEqual(self.leases()[0].session.dispatch, receipt["dispatch"])

    def test_liveness_skip_reports_its_reason_without_claiming_a_launch(self):
        self.open_lease(age=60)
        [old] = self.leases()
        with open_project(self.project.database) as store:
            store.record_harness(old, {"liveness": "exited", "observed_at": self.clock.now - 1})
        self.orca.harness[old.session.dispatch] = shown(self.clock)
        self.check()

        self.assertEqual(self.restarts(self.check()), ["skipped: worker is live or its exit is unconfirmed"])
        self.assertEqual(self.orca.starts, {})
        self.assertEqual(self.leases()[0].session, old.session)
