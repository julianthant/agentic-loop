import json
import os
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.release import release_ticket
from fleet.loop.run.custody import reconcile
from fleet.orca import OrcaError
from fleet.store import open_project, seats
from fleet.store.database import connect

from .launch_case import LaunchCase
from .support import MACHINE, REPO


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

    def test_hostless_receipt_is_shown_without_closing(self):
        self.receipt(self.lost())
        with patch.object(self.orca, "call") as call:
            self.assertIn("host", self.reported()["reason"])
            call.assert_not_called()
        self.assertEqual(self.orca.workers[0]["state"], "ready")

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
            call.assert_called_once_with("terminal", "list", "--worktree", "path:/w", "--limit", "1000")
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
