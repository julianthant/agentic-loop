from dataclasses import replace
from time import time

from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.actions import AccountHeld, Seat
from fleet.loop.run.custody import reconcile, restart_request_key, worker_start_key
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart
from fleet.loop.run.seating import dispatch_seat
from fleet.orca.adapter import OrcaError
from fleet.orca.fake import FakeOrca
from fleet.store import open_project
from fleet.store.accounts import AccountKey, UsageReading

from .support import MACHINE, ROUTE, LoopCase, row

CAP_ONE = MACHINE | {"limits": {"acct-mac": {"sessions": 1}}}
LIVE = {"projection": {"liveness": {"verdict": "live"}}}
EXITED = {"projection": {"liveness": {"verdict": "exited"}}}


class StaleHandleOrca(FakeOrca):
    def __init__(self):
        super().__init__()
        self.pane_closes = False
        self.absent = False
        self.closed = []

    def start_worker(self, **fields):
        return super().start_worker(**fields) | {"pane": "pane-1", "execution_host": "host-a"}

    def call(self, *args, **kwargs):
        if args[:2] == ("terminal", "close"):
            handle = args[3]
            if handle == "term_moved" and self.pane_closes:
                self.closed.append(handle)
                return {}
            raise OrcaError("stale" if handle != "term_moved" else "no answer",
                            "terminal_handle_stale" if handle != "term_moved" else None)
        if args[:2] == ("terminal", "list"):
            rows = [] if self.absent else [{"handle": "term_moved", "recordedPaneKey": "pane-1"}]
            return {"terminals": rows, "hostScope": {"hostIds": ["host-a"]}}
        raise AssertionError(args)


class CustodyCase(LoopCase):
    orca_type = FakeOrca

    def setUp(self):
        super().setUp()
        self.tracking.rows = []
        self.check()
        self.orca = self.orcas["mac"]

    def launch(self, issue, *, account="acct-mac", machine=CAP_ONE, orca=None, slot=True):
        return actions.launch_worker(
            orca or self.orca, self.accounts, machine, Seat("mac", account, ROUTE, "normal"),
            run="run_fleet", worktree="/w", brief="b", title=f"#{issue}", request=f"fleet:{issue}",
            occupant=(str(self.project.database), issue, "coder") if slot else None,
        )

    def incumbent(self, issue=2):
        self.tracking.rows = [row(issue, status="In Progress")]
        self.open_lease(age=60, issue=issue)
        self.orca.harness[f"ctx_old_{issue}"] = LIVE
        [lease] = self.leases()
        return lease, read_ticket(self.tracking.rows[0], MACHINE["tiers"])[1]

    def restart(self, lease, info, account):
        return restart(self.orca, self.orca, self.accounts, self.project, info,
                       Seat("mac", account, ROUTE, "normal"), Action("restart", lease.issue, "coder", 1, "normal"),
                       lease, tracking=self.tracking, run="run_fleet", machine=CAP_ONE)


class IncumbentTest(CustodyCase):
    def test_a_same_account_replacement_at_capacity_holds_while_the_incumbent_stop_is_inconclusive(self):
        lease, info = self.incumbent()
        with self.assertRaisesRegex(OrcaError, r"not confirmed stopped \(predecessor stop unconfirmed\)"):
            self.restart(lease, info, "acct-mac")
        self.assertEqual(self.orca.workers, [])
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_2"))
        self.assertIn((2, "predecessor stop unconfirmed"), [(hold["issue"], hold["reason"])
                                                            for hold in self.accounts.uncertain_launches(self.project.database)])
        del self.orca.harness["ctx_old_2"]
        with self.assertRaisesRegex(OrcaError, "not confirmed stopped"):
            self.restart(lease, info, "acct-mac")
        self.assertEqual((self.orca.workers, self.leases()[0].session), ([], lease.session))

    def test_a_cross_account_replacement_starts_nothing_and_keeps_the_incumbent_charged_until_its_stop_is_proven(self):
        lease, info = self.incumbent()
        self.accounts.record_pass({AccountKey("mac", "codex", name): UsageReading(time(), ())
                                   for name in ("acct-mac", "acct-mac-2")}, now=time())
        with self.assertRaisesRegex(OrcaError, "not confirmed stopped"):
            self.restart(lease, info, "acct-mac-2")
        self.assertEqual((self.leases()[0].session, self.orca.workers), (lease.session, []))
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(3)
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(3)

    def test_a_relabelled_incumbent_stays_charged_to_the_account_it_runs_on(self):
        lease, info = self.incumbent()
        with open_project(self.project.database) as store:
            store.replace_session(2, "coder", replace(lease.session, account="acct-mac-2"))
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(3)


class ConfirmedStopTest(CustodyCase):
    def test_a_stale_handle_with_a_live_pane_keeps_the_seat_until_the_pane_is_closed(self):
        orca = StaleHandleOrca()
        orca.ran_on = ["acct-other"]
        machine = CAP_ONE | {"goal_first": ["codex"]}
        with self.assertRaisesRegex(OrcaError, "has not confirmed"):
            self.launch(1, orca=orca, machine=machine)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)
        orca.pane_closes = True
        with self.assertRaisesRegex(OrcaError, "has not confirmed"):
            self.launch(1, orca=orca, machine=machine)
        self.assertEqual(orca.closed, [])
        orca.absent = True
        replacement = self.launch(1, orca=orca, machine=machine)
        self.assertEqual(orca.closed, [])
        self.assertNotEqual(replacement.dispatch, orca.workers[0]["dispatchId"])
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)

    def test_a_losing_claim_for_a_held_lease_is_stopped_and_frees_its_seat(self):
        self.tracking.rows = [row(1, status="In Progress")]
        _, info = read_ticket(self.tracking.rows[0], MACHINE["tiers"])
        machine = MACHINE | {"limits": {"acct-mac": {"sessions": 2}}}
        action = Action("start", 1, "coder", 0, "normal")
        actions.start(self.tracking, self.orca, self.accounts, self.project, info,
                      Seat("mac", "acct-mac", ROUTE, "normal", "aaa"), action, run="run_fleet", machine=machine)
        with self.assertRaisesRegex(RuntimeError, "another start holds"):
            actions.start(self.tracking, self.orca, self.accounts, self.project, info,
                          Seat("mac", "acct-mac", ROUTE, "normal", "bbb"), action, run="run_fleet", machine=machine)
        self.assertEqual([worker["state"] for worker in self.orca.workers], ["ready", "stopped"])
        self.assertEqual(self.leases()[0].session.dispatch, self.orca.workers[0]["dispatchId"])
        self.launch(3, machine=machine)
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(4, machine=machine)


class NoLeaseSettlementTest(CustodyCase):
    def settles_when_orca_proves_the_exit(self, *, slot):
        session = self.launch(1, slot=slot)
        self.orca.harness[session.dispatch] = LIVE
        reconcile(self.orcas, self.accounts, MACHINE["accounts"])
        with self.assertRaisesRegex(AccountHeld, "no free sessions"):
            self.launch(2)
        self.orca.harness[session.dispatch] = EXITED | {"worker": {"agentTerminalHandle": session.terminal}}
        self.assertEqual(reconcile(self.orcas, self.accounts, MACHINE["accounts"]), [session.dispatch])
        self.launch(2)

    def test_a_completed_session_that_never_holds_a_lease_frees_its_seat(self):
        self.settles_when_orca_proves_the_exit(slot=False)

    def test_a_released_pre_lease_worker_frees_its_seat_once_orca_proves_it_gone(self):
        self.settles_when_orca_proves_the_exit(slot=True)


class ReplayBeforePickTest(CustodyCase):
    def test_an_unresolved_restart_replays_its_seat_when_no_fresh_route_is_free(self):
        lease, info = self.incumbent()
        action = Action("restart", 2, "coder", 1, "normal")
        request = restart_request_key(self.accounts, self.project, action, lease)
        args = (self.accounts, CAP_ONE, self.project, action, info, None, [], [], self.orcas, "mac", self.clock.now)
        self.assertTrue(dispatch_seat(*args, lease).startswith("waiting:"))
        self.accounts.record_check(worker_start_key(request), {
            "run": "run_fleet", "host": "mac", "account": "acct-mac", "route": ROUTE, "tier": "normal",
            "orca_account": "acct-mac", "checked_at": self.clock.now})
        self.assertEqual(dispatch_seat(*args, lease),
                         Seat("mac", "acct-mac", ROUTE, "normal", receipt=((("codex", 0),), None)))
        self.assertTrue(dispatch_seat(*args, None).startswith("waiting:"))
