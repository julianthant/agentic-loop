import json
import os
from dataclasses import replace
from time import time
from unittest.mock import patch

from fleet.accounts.worker_limits import worker_id
from fleet.orca import OrcaError
from fleet.store import custody, events, open_project
from tests.cli.controls_support import ControlsCase, REPO


class HandoffCustodyTest(ControlsCase):
    def test_selected_worker_hands_off_to_a_different_account(self):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        (self.config / "worker-settings.json").write_text(json.dumps({
            "accounts": {lease.session.account: {"enabled": False}}, "projects": {}, "handoffs": [worker_id(lease)],
        }))
        path = self.root.parent / "handoff.md"
        path.write_text("Finish the change.")
        code, _, error = self.fleet("handoff", "--file", str(path), "--issue", "7", "--role", "coder",
                                    "--dispatch", lease.session.dispatch)
        self.assertEqual(code, 0, error)
        [successor] = self.leases()
        self.assertNotEqual(lease.session.account, successor.session.account)
        self.assertNotEqual(worker_id(lease), worker_id(successor))

    def line(self, resource):
        with open_project(self.database) as store:
            result = custody.listing(store, resource)
        return result["holder"]["issue"], [row["issue"] for row in result["queue"]]

    def check_fenced_handoff(self, succeeds):
        self.assertEqual(self.fleet("start", "7")[0], 0)
        [lease] = self.leases()
        old = lease.session
        waiter = replace(old, dispatch="ctx_waiter", terminal="term_waiter")
        with open_project(self.database) as store:
            store.open_lease(8, "coder", repository=REPO, stage="Coding", session=waiter)
            custody.take(store, "window", 7, dispatch=old.dispatch, terminal=old.terminal)
            custody.take(store, "window", 8, dispatch=waiter.dispatch, terminal=waiter.terminal)
            custody.take(store, "copy", 8, dispatch=waiter.dispatch, terminal=waiter.terminal)
            custody.take(store, "copy", 7, dispatch=old.dispatch, terminal=old.terminal)
        path = self.root.parent / "handoff.md"
        path.write_text("next: push the fix\n", encoding="utf-8")

        def read_head(*_args):
            events.confirm_exit(self.database, old.dispatch, time())
            self.assertEqual(self.line("window"), (7, [8]))
            self.assertEqual(self.line("copy"), (8, [7]))
            if not succeeds:
                error = OrcaError("successor start refused")
                error.refused = True
                raise error
            return "2" * 40

        with (patch.dict(os.environ, {"FLEET_DISPATCH_ID": "ctx_orchestrator"}),
              patch("fleet.cli.handoff.worktree_head", side_effect=read_head) as head):
            code, _, error = self.fleet("handoff", "--file", str(path), "--issue", "7",
                                        "--role", "coder", "--dispatch", old.dispatch)
        head.assert_called_once()
        self.assertEqual(code, 0 if succeeds else 1, error)
        self.assertEqual(self.line("window"), (7, [8]) if succeeds else (8, []))
        self.assertEqual(self.line("copy"), (8, [7]) if succeeds else (8, []))

    def test_exit_receipt_during_fenced_handoff_preserves_the_hold_and_queue_place(self):
        self.check_fenced_handoff(succeeds=True)

    def test_exit_receipt_during_an_abandoned_handoff_passes_the_hold_and_drops_the_queue_place(self):
        self.check_fenced_handoff(succeeds=False)
