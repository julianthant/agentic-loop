from time import time
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.start import Refused
from fleet.cli.release import release_ticket
from fleet.loop.run.actions import Seat, launch_worker
from fleet.loop.run.custody import reconcile
from fleet.loop.run.restart import STOP_UNCONFIRMED
from fleet.orca import OrcaError
from fleet.store import open_project, seats

from .support import MACHINE, REPO, ROUTE, LoopCase

GONE = {"terminals": [], "hostScope": {"hostIds": ["host-a"]}}
DISCONNECTED = {"terminal": {"connected": False}}


class HeldPredecessorTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("fleet.loop.run.ownership.local_store", return_value=self.accounts))
        self.loop.machine = MACHINE | {"goal_first": ["codex"]}
        self.orca = self.orcas["mac"]
        start = self.orca.start_worker

        def launch(**fields):
            return start(**fields) | {"execution_host": "host-a", "pane": "pane-old"}

        with patch.object(self.orca, "start_worker", launch):
            self.session = launch_worker(self.orca, self.accounts, self.loop.machine,
                                         Seat("mac", "acct-mac", ROUTE, "normal"), run="run_fleet", worktree="/w",
                                         brief="old", title="coder", request="prior",
                                         occupant=(str(self.project.database), 1, "coder"))
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=self.session)
        [lease] = self.leases()
        key = self.accounts.reservations(seats.predecessor, self.project.database, lease, "restart-1", time())
        self.accounts.reservations(seats.flag_replacement, key, STOP_UNCONFIRMED)
        self.context = SimpleNamespace(project=self.project, accounts=self.accounts, machine=self.loop.machine,
                                       tracking=self.tracking, orca=lambda host: self.orcas[host])

    def live(self):
        return {"terminals": [{"handle": self.session.terminal, "recordedPaneKey": "pane-old",
                               "executionHostId": "host-a"}], "hostScope": {"hostIds": ["host-a"]}}

    def holds(self):
        return [hold["reason"] for hold in self.accounts.uncertain_launches(self.project.database)]

    def observed(self, listing, shown=DISCONNECTED):
        return (patch.object(self.orca, "call", return_value=listing),
                patch.object(self.orca, "show_terminal", return_value=shown))

    def release(self, request="release-1", **options):
        with (patch("fleet.cli.release.write_card", return_value=False), patch("fleet.cli.release.GitHub"),
              patch("fleet.cli.release.find_ticket", return_value=(None, SimpleNamespace(agent=None)))):
            return release_ticket(self.context, 1, "operator release", request, **options)

    def closes(self, call):
        return [item.args for item in call.call_args_list if item.args[:2] == ("terminal", "close")]

    def test_the_loop_proves_a_leased_goal_first_coder_stopped_once_orca_no_longer_lists_its_terminal(self):
        listing, shown = self.observed(GONE)
        with listing as call, shown:
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.closes(call), [])
        self.assertEqual(self.holds(), [])
        self.assertTrue(self.accounts.reservations(seats.verified_exit, self.session.dispatch, self.session.host,
                                                   self.session.terminal))

    def test_the_loop_keeps_the_hold_while_the_leased_terminal_is_listed(self):
        listing, shown = self.observed(self.live(), {"terminal": {"connected": True}})
        with listing as call, shown:
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(self.closes(call), [])
        self.assertEqual(self.holds(), [STOP_UNCONFIRMED])

    def test_release_clears_the_hold_and_the_lease_once_the_old_terminal_is_gone(self):
        listing, shown = self.observed(GONE)
        with listing as call, shown:
            self.assertEqual(self.release()["released"], ["coder"])
        self.assertEqual(self.closes(call), [])
        self.assertEqual((self.leases(), self.holds()), ([], []))
        with open_project(self.project.database) as store:
            self.assertTrue(store.release_receipt("release-1")["finished"])

    def test_release_refuses_while_the_old_terminal_is_connected_even_when_the_operator_confirms(self):
        listing, shown = self.observed(self.live(), {"terminal": {"connected": True}})
        for options in ({}, {"stopped": True}):
            with listing as call, shown, self.assertRaisesRegex(Refused, "still open"):
                self.release(**options)
            self.assertEqual(self.closes(call), [])
        self.assertEqual([lease.session for lease in self.leases()], [self.session])
        self.assertEqual(self.holds(), [STOP_UNCONFIRMED])

    def test_an_unprovable_stop_needs_the_operator_confirmation_and_the_same_request_then_finishes(self):
        unreachable = patch.object(self.orca, "call", side_effect=OrcaError("busy", "runtime_timeout"))
        shown = patch.object(self.orca, "show_terminal", side_effect=OrcaError("busy", "runtime_timeout"))
        with unreachable, shown, self.assertRaisesRegex(Refused, "--stopped"):
            self.release()
        self.assertEqual(self.holds(), [STOP_UNCONFIRMED])
        with unreachable as call, shown:
            self.assertEqual(self.release(stopped=True)["released"], ["coder"])
        self.assertEqual(self.closes(call), [])
        self.assertEqual((self.leases(), self.holds()), ([], []))
        self.assertTrue(self.accounts.reservations(seats.verified_exit, self.session.dispatch, self.session.host,
                                                   self.session.terminal))
