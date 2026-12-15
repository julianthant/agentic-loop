import json
import os
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.release import release_ticket
from fleet.loop.decide import Action
from fleet.loop.run.actions import AccountHeld, Seat, launch_worker
from fleet.loop.run.blocked import resolve_close
from fleet.loop.run.custody import reconcile
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart
from fleet.orca import Orca, OrcaError
from fleet.store import open_project, seats
from fleet.store.database import connect
from fleet.store.seat_schema import backfill_execution_host

from .launch_case import LaunchCase
from .support import MACHINE, REPO, ROUTE, LoopCase


class LaunchProofTest(LaunchCase):
    def lost(self):
        start = self.orca.start_worker

        def lost(**kwargs):
            start(**kwargs)
            raise OSError("reply lost")

        with patch.object(self.orca, "start_worker", lost), self.assertRaisesRegex(OSError, "reply lost"):
            self.launch(MACHINE | {"goal_first": ["codex"]})
        self.revoke(self.owner.session, reclaim=True)
        [operation] = [fields["operation"] for name, fields in self.orca.calls if name == "start_worker"]
        self.enterContext(patch.dict(os.environ, {"ORCA_USER_DATA_PATH": str(self.dir)}))
        return operation

    def receipt(self, operation, **fields):
        launch = {"worktreeId": "repo::/w", "prompt": {"outcome": "handed-to-terminal"},
                  "outcome": {"kind": "terminal", "handle": "term_1", "paneKey": "pane_goal", **fields}}
        row = json.dumps({"operationId": operation, "outcome": {"status": "succeeded", "launch": launch}})
        with closing(connect(self.dir / "agent-session-domain.db")) as ledger:
            ledger.execute("CREATE TABLE agent_session_operations (operation_id TEXT, row_json TEXT)")
            ledger.execute("INSERT INTO agent_session_operations VALUES (?, ?)", (operation, row))
            ledger.commit()

    def test_missing_operation_stays_visible_even_if_a_receipt_later_appears(self):
        operation = self.lost()
        with patch.object(self.orca, "call") as call:
            report = self.reported()
            self.assertEqual((report["operation"], report["request"]), (operation, "replace"))
            self.assertIn("dispatch", report["reason"])
            self.receipt(operation, executionHostId="host-a")
            self.assertEqual(self.reported(), report)
            call.assert_not_called()
        self.assertEqual([name for name, _ in self.orca.calls if name == "start_worker"], ["start_worker"])
        self.assertEqual(self.orca.workers[0]["state"], "ready")

    def test_undelivered_replacement_prompt_never_closes_or_follows_a_stale_handle(self):
        adapter = Orca()
        receipt = {"outcome": {"kind": "terminal", "handle": "old", "paneKey": "p", "executionHostId": "host-a"},
                   "prompt": {"outcome": "not-delivered"}}
        moved = {"terminals": [{"handle": "claimed", "recordedPaneKey": "p", "executionHostId": "host-a"}]}

        def start(lock, agent, account, reselect, reserve, launch):
            return launch(reserve())

        replies = [receipt, OrcaError("stale", "terminal_handle_stale"), moved, {}]
        with (patch.object(self.orca, "start_worker", adapter.start_worker),
              patch("fleet.orca.adapter.require_codex_wrapper"),
              patch.object(adapter, "_start_on_account", start),
              patch.object(adapter, "call", side_effect=replies) as call):
            for _ in range(2):
                with self.assertRaises(OrcaError):
                    self.launch(MACHINE | {"goal_first": ["codex"]})
            self.assertEqual([entry.args[:2] for entry in call.call_args_list], [("agent", "launch")])
        self.assertIn("prompt", self.reported()["reason"])

    def test_hostless_receipt_the_terminal_list_cannot_place_is_shown_without_closing(self):
        self.receipt(self.lost())
        with patch.object(self.orca, "call", return_value={"terminals": []}) as call:
            self.assertEqual(self.reported()["reason"], seats.HOSTLESS_LAUNCH)
            self.assertEqual({entry.args[:2] for entry in call.call_args_list}, {("terminal", "list")})
        self.assertEqual(self.orca.workers[0]["state"], "ready")

    def test_hostless_receipt_records_the_listed_host_and_its_close_is_proven(self):
        self.receipt(self.lost())
        listing = {"terminals": [{"handle": "term_1", "recordedPaneKey": "pane_goal", "executionHostId": "local"}]}
        with patch.object(self.orca, "call", side_effect=[listing, listing, {}]) as call:
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(call.call_args.args, ("terminal", "close", "--terminal", "term_1"))
        dispatch = self.orca.workers[0]["dispatchId"]
        self.assertEqual(self.accounts.reservations(seats.custody, dispatch)["execution_host"], "local")
        self.assertIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(dispatch, self.accounts.reservations(seats.unresolved))

    def worker(self):
        dispatch = self.orca.workers[0]["dispatchId"]
        [worker] = [row for row in self.accounts.reservations(seats.replacements) if row["dispatch"] == dispatch]
        return worker

    def test_hostless_launch_close_is_proven_only_on_its_recorded_host_once_its_terminal_is_gone(self):
        self.receipt(self.lost())
        listing = {"terminals": [{"handle": "term_1", "recordedPaneKey": "pane_goal", "executionHostId": "local"}]}
        def busy(*args, **_options):
            if args[:2] == ("terminal", "list"):
                return listing
            raise OrcaError("busy", "runtime_timeout")

        with patch.object(self.orca, "call", side_effect=busy):
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        worker = self.worker()
        self.assertEqual((worker["uncertain"], worker["execution_host"]), ("worker close unconfirmed", "local"))
        elsewhere = {"hostScope": {"hostIds": ["runtime:other"]}, "terminals": []}
        with patch.object(self.orca, "call", return_value=elsewhere):
            self.assertFalse(resolve_close(self.orca, self.accounts, worker))
        self.assertNotIn(worker["dispatch"], self.accounts.reservations(seats.exits))
        gone = {"hostScope": {"hostIds": ["local"]}, "terminals": []}
        with patch.object(self.orca, "call", return_value=gone) as call:
            self.assertTrue(resolve_close(self.orca, self.accounts, worker))
        call.assert_called_once_with("terminal", "list", "--worktree", "path:/w", "--limit", "1000")
        self.assertIn(worker["dispatch"], self.accounts.reservations(seats.exits))

    def test_backfill_requeues_a_local_launch_flagged_for_a_missing_host_and_proves_its_close(self):
        self.receipt(self.lost())
        with patch.object(self.orca, "call", return_value={"terminals": []}):
            self.assertEqual(self.reported()["reason"], seats.HOSTLESS_LAUNCH)
        self.accounts.reservations(backfill_execution_host, "mac", "local")
        self.assertEqual((self.worker()["uncertain"], self.worker()["execution_host"]), (None, "local"))
        listing = {"terminals": [{"handle": "term_1", "recordedPaneKey": "pane_goal", "executionHostId": "local"}]}
        with patch.object(self.orca, "call", side_effect=[listing, {}]) as call:
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(call.call_args.args, ("terminal", "close", "--terminal", "term_1"))
        dispatch = self.orca.workers[0]["dispatchId"]
        self.assertIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(dispatch, self.accounts.reservations(seats.unresolved))

    def test_stale_handle_never_follows_a_pane_to_an_owned_terminal(self):
        self.receipt(self.lost(), executionHostId="host-a")
        with open_project(self.dir / "second.db") as other:
            self.accounts.reservations(seats.serve, [self.db, self.dir / "second.db"])
            other.open_lease(2, "coder", repository=REPO, stage="Coding",
                             session=replace(self.owner.session, dispatch="ctx_next", terminal="term_next"))
        listing = {"terminals": [{"handle": "term_next", "recordedPaneKey": "pane_goal", "executionHostId": "host-a"}]}
        with patch.object(self.orca, "call", return_value=listing) as call:
            self.assertIn("handle", self.reported()["reason"])
            self.reported()
            self.assertEqual({entry.args for entry in call.call_args_list},
                             {("terminal", "list", "--worktree", "path:/w", "--limit", "1000")})
        self.assertFalse(any(name in ("stop_worker", "close_terminal") for name, _ in self.orca.calls))

    def test_exact_close_success_is_exit_proof_and_is_never_repeated(self):
        self.receipt(self.lost(), executionHostId="host-a")
        listing = {"terminals": [{"handle": "term_1", "recordedPaneKey": "pane_goal", "executionHostId": "host-a"}]}
        with patch.object(self.orca, "call", side_effect=[listing, {}, OrcaError("stale", "terminal_not_found")]) as call:
            for _ in range(2):
                reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args.args, ("terminal", "close", "--terminal", "term_1"))
        dispatch = self.orca.workers[0]["dispatchId"]
        self.assertIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(dispatch, self.accounts.reservations(seats.unresolved))

    def test_release_clears_the_unresolved_reservation_without_guessing_a_terminal(self):
        self.lost()
        self.reported()
        self.revoke(self.leases()[0].session)
        controls = SimpleNamespace(project=self.project, accounts=self.accounts, tracking=self.tracking)
        with (patch("fleet.cli.release.find_ticket", return_value=(None, SimpleNamespace(agent=None))),
              patch("fleet.cli.release.write_card", return_value=False)):
            release_ticket(controls, 1, "cleared", "release-1")
        self.assertEqual(self.check()["uncertain_replacements"], [])
        self.assertEqual(self.accounts.reservations(seats.replacements), [])
        self.assertEqual(self.orca.workers[0]["state"], "ready")


class PredecessorProofTest(LoopCase):
    def previous(self, age=16 * 60):
        self.loop.machine = MACHINE | {"goal_first": ["codex"]}
        orca = self.orcas["mac"]
        start = orca.start_worker

        def launch(**fields):
            return start(**fields) | {"execution_host": "host-a", "pane": "pane-old"}

        with patch.object(orca, "start_worker", launch):
            session = launch_worker(orca, self.accounts, self.loop.machine, Seat("mac", "acct-mac", ROUTE, "normal"),
                                    run="run_fleet", worktree="/w", brief="old", title="coder", request="prior",
                                    occupant=(str(self.project.database), 1, "coder"))
        with open_project(self.project.database, clock=lambda: self.clock.now - age) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
        return session

    def closing(self, session):
        listing = {"terminals": [{"handle": session.terminal, "recordedPaneKey": "pane-old", "executionHostId": "host-a"}],
                   "hostScope": {"hostIds": ["host-a"]}}

        def answer(*args, **_):
            if args[:2] == ("terminal", "close"):
                listing["terminals"] = []
                return {}
            return listing

        return answer

    def test_a_dead_launched_coder_restarts_launched_and_its_terminal_is_closed(self):
        session = self.previous()
        with patch.object(self.orcas["mac"], "call", side_effect=self.closing(session)) as call:
            self.check()
        closes = [item.args for item in call.call_args_list if item.args[:2] == ("terminal", "close")]
        self.assertEqual(closes, [("terminal", "close", "--terminal", session.terminal)])
        [_, start] = [fields for name, fields in self.orcas["mac"].calls if name == "start_worker"]
        self.assertTrue(start["goal_first"] and start["brief"].startswith("Implement "))
        [lease] = self.leases()
        self.assertEqual(lease.restarts, 1)
        bound = self.accounts.read_worker_environment(lease.session.terminal)["values"]
        self.assertEqual(bound["FLEET_DISPATCH_ID"], lease.session.dispatch)

    def test_an_already_absent_goal_first_coder_restarts_once_without_a_close(self):
        old = self.previous()
        orca = self.orcas["mac"]
        listing = {"terminals": [], "hostScope": {"hostIds": ["host-a"]}}
        with patch.object(orca, "call", return_value=listing) as call:
            self.check()
        self.assertEqual({item.args for item in call.call_args_list},
                         {("terminal", "list", "--worktree", "path:/w", "--limit", "1000")})
        self.assertTrue(self.accounts.reservations(seats.verified_exit, old.dispatch, old.host, old.terminal))
        [lease] = self.leases()
        self.assertNotEqual(lease.session.dispatch, old.dispatch)
        self.assertEqual(lease.restarts, 1)
        self.assertEqual(sum(name == "start_worker" for name, _ in orca.calls), 2)

    def test_a_full_seat_waits_for_capacity_before_an_exact_agent_close(self):
        session = self.previous(age=1)
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        machine = self.loop.machine | {"limits": {"acct-mac": {"sessions": 1}}}
        orca = self.orcas["mac"]
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            restart(orca, orca, self.accounts, self.project, info, Seat("mac", "acct-mac", ROUTE, "normal"),
                    Action("restart", 1, "coder", 1, "normal"), self.leases()[0], tracking=self.tracking,
                    run="run_fleet", machine=machine)
        self.assertEqual(self.leases()[0].session, session)
        machine["limits"]["acct-mac"]["sessions"] = 2
        with patch.object(orca, "call", side_effect=self.closing(session)) as call:
            restart(orca, orca, self.accounts, self.project, info, Seat("mac", "acct-mac", ROUTE, "normal"),
                    Action("restart", 1, "coder", 1, "normal"), self.leases()[0], tracking=self.tracking,
                    run="run_fleet", machine=machine)
        calls = [item.args[:2] for item in call.call_args_list]
        self.assertEqual(calls, [("terminal", "list"), ("terminal", "close"), ("terminal", "list")])
        self.assertEqual(call.call_args_list[1].args, ("terminal", "close", "--terminal", session.terminal))
        self.assertEqual(self.leases()[0].restarts, 1)

    def test_a_stale_predecessor_handle_is_reported_without_following_the_pane(self):
        self.previous()
        listing = {"terminals": [{"handle": "other", "recordedPaneKey": "pane-old", "executionHostId": "host-a"}]}
        with patch.object(self.orcas["mac"], "call", return_value=listing) as call:
            self.check()
            self.assertEqual({item.args for item in call.call_args_list},
                             {("terminal", "list", "--worktree", "path:/w", "--limit", "1000")})
        self.assertFalse(any(name == "stop_worker" for name, _ in self.orcas["mac"].calls))
        [entry] = self.accounts.uncertain_launches(self.project.database)
        self.assertIn("handle", entry["reason"])
