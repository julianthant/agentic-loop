import json
import os
import unittest
from dataclasses import replace
from time import time
from unittest.mock import patch

from fleet.accounts.usage import hold_for_quota
from fleet.loop.run.actions import worker_start_key
from fleet.loop.run.custody import stop_confirmed
from fleet.orca import OrcaError
from fleet.store import LeaseSession, coder_sessions, open_project, write_head_author
from fleet.store.accounts import AccountKey, AccountsStore
from tests.cli import test_controls as controls

SOL, OPUS = controls.SOL, controls.OPUS


class HandoffTest(unittest.TestCase):
    setUp = controls.ControlsTest.setUp
    orca_at = controls.ControlsTest.orca_at
    read_usage = controls.ControlsTest.read_usage
    fleet = controls.ControlsTest.fleet
    leases = controls.ControlsTest.leases
    live_workers = controls.ControlsTest.live_workers
    starts = controls.ControlsTest.starts

    def handoff(self, role="coder", dispatch="ctx_1", issue="7"):
        path = self.root.parent / "handoff.md"
        path.write_text("next: push the fix\n", encoding="utf-8")
        return self.fleet("handoff", "--file", str(path), "--issue", issue, "--role", role, "--dispatch", dispatch)

    def coder(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        return lease

    def test_coder_handoff_keeps_the_lease_row_and_moves_it_to_the_new_session(self):
        before = self.coder()
        code, out, err = self.handoff()
        self.assertEqual((code, err), (0, ""))
        [lease] = self.leases()
        [worker] = self.live_workers()
        self.assertEqual(lease.session.dispatch, worker["dispatchId"])
        self.assertNotEqual(lease.session.dispatch, before.session.dispatch)
        self.assertEqual((lease.started_at, lease.restarts, lease.stage), (before.started_at, 0, before.stage))
        self.assertEqual(json.loads(out)["dispatch"], worker["dispatchId"])
        handoff = self.root / "roadmap" / "tickets" / "7" / "handoff-coder.md"
        self.assertEqual(handoff.read_text(encoding="utf-8"), "next: push the fix\n")
        self.assertIn(str(handoff), self.starts()[-1]["brief"])
        self.assertEqual(self.starts()[-1]["worktree"], self.starts()[0]["worktree"])
        self.assertEqual((self.starts()[-1]["run"], self.starts()[-1]["account"]), ("run_fleet", "provider-id"))

    def test_inline_handoff_has_no_proven_starting_head(self):
        with patch("fleet.loop.run.actions.worktree_head", return_value="1" * 40) as read:
            first = self.coder()
            with patch.dict(os.environ, {"FLEET_DISPATCH_ID": first.session.dispatch}):
                self.assertEqual(self.handoff(dispatch=first.session.dispatch)[0], 0)
        self.assertEqual(read.call_count, 1)
        [lease] = self.leases()
        with open_project(self.database) as store:
            sessions = coder_sessions(store, 7)

        self.assertEqual([(entry["dispatch"], entry["base"]) for entry in sessions],
                         [(first.session.dispatch, "1" * 40), (lease.session.dispatch, None)])

    def test_start_replays_the_reservation_after_a_lost_reply_and_head_change(self):
        start = self.orca.start_worker
        bases = []

        def lose_first_reply(**fields):
            receipt = start(**fields)
            bases.append(self.accounts.check_state(worker_start_key(fields["request"]))["result"].get("base"))
            if len(bases) == 1:
                raise OrcaError("reply lost", code="runtime_timeout")
            return receipt

        with patch.object(self.orca, "start_worker", side_effect=lose_first_reply):
            with patch("fleet.loop.run.actions.worktree_head", return_value="1" * 40):
                self.assertEqual(self.fleet("start", "7")[0], 1)
            with patch("fleet.loop.run.actions.worktree_head", return_value="2" * 40) as read:
                accepted = self.coder()
        read.assert_not_called()
        with open_project(self.database) as store:
            [session] = coder_sessions(store, 7)
        self.assertEqual(bases, ["1" * 40, "1" * 40])
        self.assertEqual((session["dispatch"], session["base"]), (accepted.session.dispatch, "1" * 40))
        self.assertEqual(len(self.live_workers()), 1)

    def test_an_account_mismatch_records_the_accepted_attempts_starting_head(self):
        self.orca.ran_on = ["wrong-account", "provider-id"]
        with patch("fleet.loop.run.actions.worktree_head", side_effect=["1" * 40, "2" * 40]):
            accepted = self.coder()
        with open_project(self.database) as store:
            [session] = coder_sessions(store, 7)
        self.assertEqual((session["dispatch"], session["base"]), (accepted.session.dispatch, "2" * 40))
        self.assertEqual(len(self.live_workers()), 1)

    def test_replaying_a_legacy_start_reservation_cannot_invent_its_base(self):
        start = self.orca.start_worker

        def legacy_start(**fields):
            start(**fields)
            key = worker_start_key(fields["request"])
            intent = self.accounts.check_state(key)["result"]
            intent.pop("base", None)
            self.accounts.record_check(key, intent | {"checked_at": time()})
            raise OrcaError("reply lost", code="runtime_timeout")

        with (patch.object(self.orca, "start_worker", side_effect=legacy_start),
              patch("fleet.loop.run.actions.worktree_head", return_value="1" * 40)):
            self.assertEqual(self.fleet("start", "7")[0], 1)
        with patch("fleet.loop.run.actions.worktree_head", return_value="2" * 40) as read:
            self.coder()
        read.assert_not_called()
        with open_project(self.database) as store:
            self.assertIsNone(coder_sessions(store, 7)[0]["base"])

    def test_a_restart_stops_the_incumbent_before_it_samples_the_successors_head(self):
        with patch("fleet.loop.run.actions.worktree_head", return_value="1" * 40):
            first = self.coder()
        start = self.orca.start_worker

        def read_head(*_args):
            workers = self.live_workers()
            if not workers:
                return "2" * 40  # The incumbent committed while stopping.
            return "1" * 40 if workers[0]["dispatchId"] == first.session.dispatch else "3" * 40

        def lose_first_reply(**fields):
            receipt = start(**fields)
            if not lost:
                lost.append(receipt["dispatch"])
                raise OrcaError("reply lost", code="runtime_timeout")
            return receipt

        lost = []
        with (patch("fleet.loop.run.actions.worktree_head", side_effect=read_head) as read,
              patch.object(self.orca, "start_worker", side_effect=lose_first_reply)):
            self.assertEqual(self.fleet("restart", "7")[0], 1)
            self.assertEqual(self.fleet("restart", "7")[0], 0)
        [lease] = self.leases()
        with open_project(self.database) as store:
            sessions = coder_sessions(store, 7)

        read.assert_called_once()
        self.assertEqual(lost, [lease.session.dispatch])
        self.assertEqual(len(self.live_workers()), 1)
        self.assertEqual([(entry["dispatch"], entry["base"]) for entry in sessions],
                         [(first.session.dispatch, "1" * 40), (lease.session.dispatch, "2" * 40)])

    def test_an_unconfirmed_stop_keeps_the_incumbent_charged_on_its_full_account(self):
        with patch("fleet.loop.run.actions.worktree_head", return_value="1" * 40):
            first = self.coder()
            self.orca.fail_next("stop_worker", code="runtime_timeout")
            with patch.dict(os.environ, {"FLEET_DISPATCH_ID": "ctx_orchestrator"}):
                self.assertEqual(self.handoff(dispatch=first.session.dispatch)[::2], (75, "fleet handoff: waiting: no free sessions\n"))
        with open_project(self.database) as store:
            self.assertEqual([entry["base"] for entry in coder_sessions(store, 7)], ["1" * 40])
        self.assertEqual((len(self.live_workers()), self.leases()[0].session), (1, first.session))

    def test_a_goal_first_coder_hands_off_from_its_agent_terminal_with_the_documented_command(self):
        config = self.config / "config.toml"
        config.write_text('goal_first = ["codex"]\n' + config.read_text(encoding="utf-8"), encoding="utf-8")
        with patch("fleet.loop.run.actions.git", return_value=(0, "1" * 40)):
            before = self.coder()
        self.assertTrue(before.session.dispatch.startswith("launch-"))
        worker = self.root.parent / "worker-worktree"
        worker.mkdir()
        (worker / "handoff.md").write_text("next: push the fix\n", encoding="utf-8")
        session = {"FLEET_ISSUE": "7", "FLEET_ROLE": "coder", "FLEET_DISPATCH_ID": before.session.dispatch,
                   "ORCA_TERMINAL_HANDLE": before.session.terminal, "ORCA_AGENT_LAUNCH_TOKEN": "token"}
        self.orca.terminal_replies = [(0, "{}\n")]
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(worker)
        with patch.dict("os.environ", session), patch("sys.argv", ["bin/fleet", "handoff", "--file", "handoff.md"]):
            self.assertEqual(self.fleet("handoff", "--file", "handoff.md")[0], 0)
        relayed = next(fields["argv"] for name, fields in self.orca.calls if name == "terminal_output")
        self.assertEqual(relayed[relayed.index("--file", relayed.index("--file") + 1) + 1],
                         str((worker / "handoff.md").resolve()))
        os.chdir(self.root)
        def current_head(*_args):
            return 0, "1" * 40 if self.live_workers() else "2" * 40

        start = self.orca.start_worker

        def lose_reply(**fields):
            start(**fields)
            raise OrcaError("reply lost", code="runtime_timeout")

        with patch("fleet.loop.run.actions.git", side_effect=current_head) as read:
            with patch.object(self.orca, "start_worker", side_effect=lose_reply):
                self.assertEqual(self.fleet(*relayed[relayed.index("handoff"):])[0], 1)
            code, out, err = self.fleet(*relayed[relayed.index("handoff"):])
        self.assertEqual((code, err), (0, ""))
        [lease] = self.leases()
        self.assertTrue(lease.session.dispatch.startswith("launch-"))
        self.assertNotEqual(lease.session.dispatch, before.session.dispatch)
        with open_project(self.database) as store:
            self.assertEqual([entry["base"] for entry in coder_sessions(store, 7)], ["1" * 40, "2" * 40])
        read.assert_called_once()
        self.assertIn(("stop_worker", {"dispatch": before.session.dispatch, "terminal": before.session.terminal}),
                      self.orca.calls)

    def test_old_session_is_stopped_only_after_the_new_one_is_confirmed(self):
        before = self.coder()
        with patch.dict(os.environ, {"FLEET_DISPATCH_ID": before.session.dispatch}):
            self.assertEqual(self.handoff(dispatch=before.session.dispatch)[0], 0)
        names = [name for name, _ in self.orca.calls]
        self.assertLess(len(names) - 1 - names[::-1].index("start_worker"), names.index("stop_worker"))
        self.assertEqual(self.orca.calls[names.index("stop_worker")][1], {"dispatch": "ctx_1", "terminal": "term_1"})

    def test_a_failed_successor_start_stops_nothing(self):
        before = self.coder()
        self.orca.fail_next("start_worker")
        self.assertEqual(self.handoff()[0], 1)
        self.assertNotIn("stop_worker", [name for name, _ in self.orca.calls])
        [lease] = self.leases()
        self.assertEqual((lease.session, lease.updated_at), (before.session, before.updated_at))

    def test_no_free_seat_stops_nothing_and_says_so(self):
        lease = self.coder()
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(lease.session, tier="hard"))
        hold_for_quota(self.accounts_store(), AccountKey("mac", "claude", "acct-claude"), resets_at=time() + 3600)
        code, out, err = self.handoff()
        self.assertEqual((code, out), (75, ""))
        self.assertIn("keeps running", err)
        self.assertEqual(len(self.live_workers()), 1)
        self.assertNotIn("stop_worker", [name for name, _ in self.orca.calls])
        self.assertEqual(self.leases()[0].session.dispatch, lease.session.dispatch)

    def test_reviewer_handoff_takes_a_model_other_than_the_coders(self):
        self.coder()
        with open_project(self.database) as store:
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
            with store._connection:
                write_head_author(store, 7, "abc123", SOL)
        code, _, err = self.handoff("reviewer", "ctx_r")
        self.assertEqual((code, err), (0, ""))
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual((reviewer.session.route, reviewer.commit), (OPUS, "abc123"))
        self.assertEqual(self.starts()[-1]["title"], "#7 reviewer · opus")
        self.assertIn("reviewer skill", self.starts()[-1]["brief"])

    def test_legacy_reviewer_handoff_can_seat_an_earlier_coder_model(self):
        self.coder()
        with open_project(self.database) as store, store._connection as connection:
            connection.execute("DELETE FROM coder_sessions WHERE issue = 7")
            connection.execute("INSERT INTO coder_routes VALUES (7, ?)", (OPUS,))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
        code, _, err = self.handoff("reviewer", "ctx_r")
        self.assertEqual((code, err), (0, ""))
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual(reviewer.session.route, OPUS)
        self.assertNotEqual(reviewer.session.dispatch, "ctx_r")

    def test_reviewer_handoff_uses_history_for_a_head_from_before_the_oldest_base(self):
        coder = self.coder()
        base = "a" * 40
        with open_project(self.database) as store, store._connection as connection:
            connection.execute("UPDATE coder_sessions SET base = ? WHERE issue = 7", (base,))
            write_head_author(store, 7, base, base)
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit=base,
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, coder.session.tier))
        self.assertEqual(self.handoff("reviewer", "ctx_r")[0], 0)
        self.assertEqual(self.starts()[-1]["title"], "#7 reviewer · opus")

    def test_reviewer_handoff_takes_an_earlier_coder_model(self):
        coder = self.coder()
        self.assertTrue(stop_confirmed(self.orca, self.accounts_store(), coder.session.dispatch, coder.session.terminal))
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_takeover", account="acct-claude",
                                                      route=OPUS))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
            with store._connection:
                write_head_author(store, 7, "abc123", OPUS)

        code, _, err = self.handoff("reviewer", "ctx_r")

        self.assertEqual((code, err), (0, ""))
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual(reviewer.session.route, SOL)

    def test_reviewer_handoff_waits_when_the_only_models_are_held_or_full(self):
        coder = self.coder()
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_takeover", account="acct-claude",
                                                      route=OPUS))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
            with store._connection:
                write_head_author(store, 7, "abc123", OPUS)
        for agent in ("codex", "claude"):
            hold_for_quota(self.accounts_store(), AccountKey("mac", agent, f"acct-{agent}"), resets_at=time() + 3600)
        code, out, err = self.handoff("reviewer", "ctx_r")
        self.assertEqual((code, out), (75, ""))
        self.assertIn("quota hold", err)
        self.assertNotIn("stop_worker", [name for name, _ in self.orca.calls])
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual(reviewer.session.dispatch, "ctx_r")

    def test_reviewer_handoff_falls_back_to_the_head_author_after_a_pending_reroute(self):
        machine = controls.MACHINE.replace("acct-codex = { sessions = 1 }", "acct-codex = { sessions = 2 }")
        (self.config / "config.toml").write_text(machine, encoding="utf-8")
        coder = self.coder()
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(coder.session, account="acct-claude", route=OPUS))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
            with store._connection:
                write_head_author(store, 7, "abc123", SOL)
        hold_for_quota(self.accounts_store(), AccountKey("mac", "claude", "acct-claude"), resets_at=time() + 3600)
        code, out, err = self.handoff("reviewer", "ctx_r")
        self.assertEqual(code, 0, err)
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual((reviewer.session.dispatch, reviewer.session.route, reviewer.same_model_fallback),
                         (json.loads(out)["dispatch"], SOL, True))
        self.assertIn("same_model_fallback", self.starts()[-1]["brief"])

    def test_reviewer_handoff_takes_the_free_target_of_a_pending_reroute(self):
        coder = self.coder()
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_opus", account="acct-claude",
                                                      route=OPUS))
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_sol"))
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_sol", account="", route=OPUS))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
            with store._connection:
                write_head_author(store, 7, "abc123", SOL)
        hold_for_quota(self.accounts_store(), AccountKey("mac", "codex", "acct-codex"), resets_at=time() + 3600)

        code, _, err = self.handoff("reviewer", "ctx_r")

        self.assertEqual((code, err), (0, ""))
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual(reviewer.session.route, OPUS)
        self.assertNotEqual(reviewer.session.dispatch, "ctx_r")

    def test_reviewer_handoff_avoids_the_head_author_not_a_takeover_that_pushed_nothing(self):
        coder = self.coder()
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_opus", account="acct-claude",
                                                      route=OPUS))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))
            with store._connection:
                write_head_author(store, 7, "abc123", coder.session.route)
        hold_for_quota(self.accounts_store(), AccountKey("mac", "codex", "acct-codex"), resets_at=time() + 3600)

        code, _, err = self.handoff("reviewer", "ctx_r")

        self.assertEqual((code, err), (0, ""))
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual(reviewer.session.route, OPUS)
        self.assertNotEqual(reviewer.session.dispatch, "ctx_r")

    def test_a_reviewer_lease_without_a_recorded_author_stays_put_after_a_takeover(self):
        coder = self.coder()
        with open_project(self.database) as store:
            store.replace_session(7, "coder", replace(coder.session, dispatch="ctx_opus", account="acct-claude",
                                                      route=OPUS))
            store.open_lease(7, "reviewer", repository=controls.REPO, stage="Reviewing", commit="abc123",
                             session=LeaseSession("ctx_r", "term_r", "mac", "acct-claude", OPUS, "normal"))

        code, out, err = self.handoff("reviewer", "ctx_r")

        self.assertEqual((code, out), (75, ""))
        self.assertIn("no recorded author for abc123", err)
        self.assertEqual(len(self.starts()), 1)
        reviewer = next(lease for lease in self.leases() if lease.role == "reviewer")
        self.assertEqual(reviewer.session.dispatch, "ctx_r")

    def test_a_session_that_does_not_hold_the_lease_is_refused(self):
        self.coder()
        code, _, err = self.handoff(dispatch="ctx_other")
        self.assertEqual(code, 1)
        self.assertIn("does not hold", err)
        self.assertEqual(len(self.orca.workers), 1)

    def test_orchestrator_handoff_opens_a_tab_on_the_orchestrator_model_then_closes_the_old_one(self):
        closed = []
        self.orca.call = lambda *args: closed.append(args) or {}
        path = self.root.parent / "orchestrator.md"
        path.write_text("state\n", encoding="utf-8")
        code, _, err = self.fleet("handoff", "--orchestrator", "--file", str(path), "--from", "term_old")
        self.assertEqual((code, err), (0, ""))
        [(_, opened)] = [call for call in self.orca.calls if call[0] == "open_terminal"]
        self.assertEqual(opened["title"], "orchestrator")
        self.assertTrue(opened["command"].startswith("claude --model opus --effort medium "))
        self.assertIn(str(path.resolve()), opened["command"])
        self.assertEqual(closed, [("terminal", "close", "--terminal", "term_old", "--tab")])
        self.assertEqual(self.accounts_store().check_state("orchestrator")["result"]["terminal"], "term_plain_1")

    def test_register_orchestrator_adopts_the_existing_terminal_without_opening_one(self):
        self.orca.titles["term_operator"] = "Current turn"
        with patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_operator"}):
            code, out, err = self.fleet("handoff", "--register-orchestrator")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["terminal"], "term_operator")
        self.assertEqual(self.accounts_store().check_state("orchestrator")["result"]["terminal"], "term_operator")
        self.assertNotIn("open_terminal", [name for name, _ in self.orca.calls])

    def accounts_store(self):
        return AccountsStore(self.root.parent / "config" / "accounts.sqlite3")
