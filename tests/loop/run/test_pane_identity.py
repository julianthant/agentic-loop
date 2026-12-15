from dataclasses import replace
from unittest.mock import patch

from fleet.loop.run.actions import Seat, launch_worker
from fleet.loop.run.custody import reconcile
from fleet.loop.run.ownership import fence
from fleet.loop.run.terminal_proof import STALE_HANDLE
from fleet.orca import OrcaError
from fleet.store import open_project, seats

from . import test_launch_proof as proof
from .launch_case import LaunchCase
from .support import MACHINE, REPO, ROUTE, LoopCase

PANE = "tab_goal:leaf_goal"
SCOPE = {"hostIds": ["host-a"], "omittedHostIds": []}


def listing(handle, tab="tab_goal", leaf="leaf_goal"):
    row = {"handle": handle, "tabId": tab, "leafId": leaf, "executionHostId": "host-a"}
    return {"hostScope": SCOPE, "terminals": [row], "truncated": False}


class Calls:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def __call__(self, *args, **_options):
        self.calls.append(args)
        if args[:2] == ("terminal", "close"):
            self.reply = self.reply | {"terminals": [row for row in self.reply["terminals"] if row.get("handle") != args[3]]}
        return self.reply if args[:2] == ("terminal", "list") else {}

    def closes(self):
        return [args[3] for args in self.calls if args[:2] == ("terminal", "close")]


class OrphanPaneTest(LaunchCase):
    lost, receipt, worker = proof.LaunchProofTest.lost, proof.LaunchProofTest.receipt, proof.LaunchProofTest.worker

    def settle(self, reply):
        calls = Calls(reply)
        with patch.object(self.orca, "call", side_effect=calls):
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        return calls

    def assert_recovered(self, calls):
        self.assertEqual(calls.closes(), ["term_1"])
        dispatch = self.orca.workers[0]["dispatchId"]
        self.assertIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertNotIn(dispatch, self.accounts.reservations(seats.unresolved))
        self.assertEqual(self.settle(listing("term_1")).closes(), [])

    def test_a_current_listing_without_a_recorded_key_closes_only_the_orphan(self):
        self.receipt(self.lost(), executionHostId="host-a", paneKey=PANE)
        self.assert_recovered(self.settle(listing("term_1")))
        [lease] = self.leases()
        self.assertEqual((lease.session.dispatch, lease.session.terminal), ("ctx_new", "term_new"))

    def test_a_flagged_orphan_is_rechecked_each_loop_and_recovers_once_its_pane_is_proven(self):
        self.receipt(self.lost(), executionHostId="host-a", paneKey=PANE)
        for _ in range(2):
            self.assertEqual(self.settle(listing("term_moved")).closes(), [])
            self.assertEqual(self.worker()["uncertain"], STALE_HANDLE)
        self.assert_recovered(self.settle(listing("term_1")))
        [lease] = self.leases()
        self.assertEqual(lease.session.terminal, "term_new")

    def test_a_flagged_orphan_of_a_closed_ticket_recovers_with_the_same_proof(self):
        self.receipt(self.lost(), executionHostId="host-a", paneKey=PANE)
        self.settle(listing("term_1", leaf="other"))
        self.assertEqual(self.worker()["uncertain"], STALE_HANDLE)
        self.revoke(replace(self.owner.session, dispatch="ctx_new", terminal="term_new"))
        self.assertEqual(self.leases(), [])
        self.assert_recovered(self.settle(listing("term_1")))

    def test_incomplete_rows_keep_a_flagged_orphan_uncertain_without_an_exit(self):
        self.receipt(self.lost(), executionHostId="host-a", paneKey=PANE)
        exact = listing("term_1")
        moved = {"handle": "term_moved", "executionHostId": "host-a"}
        incomplete = ({}, {"handle": "term_moved", "tabId": "tab_goal"}, moved, moved | {"tabId": None, "leafId": None})
        for extra in incomplete:
            reply = exact | {"terminals": exact["terminals"] + [extra]}
            for _ in range(2):
                self.assertEqual(self.settle(reply).closes(), [])
                self.assertEqual(self.worker()["uncertain"], STALE_HANDLE)
        stale = OrcaError("stale", "terminal_handle_stale")
        with patch.object(self.orca, "show_terminal", side_effect=stale):
            for extra in incomplete:
                for _ in range(2):
                    self.assertEqual(self.settle(exact | {"terminals": [extra]}).closes(), [])
                    self.assertEqual(self.worker()["uncertain"], STALE_HANDLE)
        dispatch = self.worker()["dispatch"]
        self.assertNotIn(dispatch, self.accounts.reservations(seats.exits))
        self.assertIn(dispatch, self.accounts.reservations(seats.unresolved))
        self.assertEqual(self.leases()[0].session.terminal, "term_new")

    def test_a_flagged_orphan_never_clears_another_claim(self):
        self.receipt(self.lost(), executionHostId="host-a", paneKey=PANE)
        self.settle(listing("term_moved"))
        key = self.worker()["request"]
        self.accounts.reservations(seats.blocked_attempt, key, self.worker()["dispatch"], "mac", "term_1",
                                   STALE_HANDLE, "worker close unconfirmed")
        self.assertEqual(self.settle(listing("term_1")).closes(), [])
        self.assertEqual(self.worker()["uncertain"], "worker close unconfirmed")


class IncumbentPaneTest(LoopCase):
    def incumbent(self):
        self.loop.machine = MACHINE | {"goal_first": ["codex"]}
        orca = self.orcas["mac"]
        start = orca.start_worker
        with patch.object(orca, "start_worker", lambda **fields: start(**fields) | {
                "execution_host": "host-a", "pane": PANE}):
            session = launch_worker(orca, self.accounts, self.loop.machine, Seat("mac", "acct-mac", ROUTE, "normal"),
                                    run="run_fleet", worktree="/w", brief="old", title="coder", request="prior",
                                    occupant=(str(self.project.database), 1, "coder"))
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            [lease] = store.list_leases()
            store.freeze_brief(lease, "next")
        return orca, lease

    def fence(self, orca, lease, reply):
        calls = Calls(reply)
        with patch.object(orca, "call", side_effect=calls):
            fenced = fence(orca, self.accounts, MACHINE["accounts"], self.project.database, lease, "next")
        return fenced, calls

    def test_a_flagged_incumbent_is_closed_only_by_its_fence_once_its_pane_is_proven(self):
        orca, lease = self.incumbent()
        terminal = lease.session.terminal
        self.assertEqual(self.fence(orca, lease, listing("term_moved"))[0], False)
        [entry] = self.accounts.uncertain_launches(self.project.database)
        self.assertEqual(entry["reason"], STALE_HANDLE)
        self.assertEqual(self.fence(orca, lease, listing("term_moved"))[1].closes(), [])
        calls = Calls(listing(terminal))
        with patch.object(orca, "call", side_effect=calls):
            reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        self.assertEqual(calls.closes(), [])
        fenced, calls = self.fence(orca, lease, listing(terminal))
        self.assertEqual([args[:2] for args in calls.calls], [("terminal", "list"), ("terminal", "close"), ("terminal", "list")])
        self.assertEqual((fenced, calls.closes()), (True, [terminal]))
        self.assertTrue(self.accounts.reservations(seats.verified_exit, lease.session.dispatch, "mac", terminal))
        self.assertEqual(self.accounts.uncertain_launches(self.project.database), [])
