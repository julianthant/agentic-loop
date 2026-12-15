from pathlib import Path
from unittest.mock import patch

from fleet.orca.adapter import OrcaError
from fleet.store import LeaseSession, open_project, seats

from .support import REPO, ROUTE
from .test_switch_jobs import SwitchCase


class SeatSwitchStopTest(SwitchCase):
    def switch(self, old, probe=None):
        start = self.orca.start_worker
        seen = []

        def start_after_stop(**fields):
            prepare = fields["before_start"]

            def observed():
                prepared = prepare()
                seen.append(probe() if probe else (self.orca.harness.get(old) or {}).get("worker", {}).get("state"))
                return prepared

            return start(**fields | {"before_start": observed})

        with patch.object(self.orca, "start_worker", start_after_stop):
            self.check()
        return seen, self.check()

    def held(self, result):
        return [(hold["issue"], hold["reason"]) for hold in result["uncertain_replacements"]]

    def test_a_live_predecessor_is_stopped_before_the_replacement_starts(self):
        seen, _ = self.switch("ctx_old_1")
        self.assertEqual(seen, ["stopped"])
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac-2", 1))
        self.assertEqual(len(self.orca.workers), 1)

    def test_a_predecessor_that_survives_its_stop_holds_the_ticket_and_starts_nothing(self):
        self.orca.harness["ctx_old_1"] = {"worker": {"state": "ready"}}
        with patch.object(self.orca, "stop_worker", return_value={}):
            seen, result = self.switch("ctx_old_1")
        self.assertEqual((seen, self.orca.workers), ([], []))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertIn((1, "predecessor close unconfirmed"), self.held(result))
        states = [record["state"] for record in result["actions"] if record["kind"] == "switch"]
        self.assertTrue(any("not confirmed stopped" in state for state in states), states)
        with open_project(self.project.database) as store:
            self.assertIsNone(store.replacement_request("ctx_old_1"))

    def launched_lease(self):
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder", session=self.leases()[0].session)
            store.open_lease(1, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("launch-old-1", "term_old_1", "mac", "acct-mac", ROUTE, "normal"))
        self.orca.harness["launch-old-1"] = {"worker": {"state": "ready"}}
        return self.leases()[0]

    def goal_first_switch(self, *, pane_survives_close):
        lease = self.launched_lease()
        key = self.accounts.reservations(seats.predecessor, str(Path(self.project.database).resolve()), lease,
                                         "fleet:old-launch", self.clock.now, register_only=True)
        self.accounts.reservations(seats.note_dispatch, key, "launch-old-1", terminal="term_old_1", host="mac",
                                   worktree="/w-old", pane="pane-old", execution_host="host-a")
        live, closes, call = [True], [], self.orca.call

        def terminals(*args, **kwargs):
            if args[:2] == ("terminal", "list"):
                rows = [{"handle": "term_old_1", "recordedPaneKey": "pane-old", "executionHostId": "host-a"}]
                return {"terminals": rows if live[0] else [], "hostScope": {"hostIds": ["host-a"]}}
            if args[:2] == ("terminal", "close"):
                closes.append(args[3])
                live[0] = pane_survives_close
                return {}
            return call(*args, **kwargs)

        with patch.object(self.orca, "call", terminals):
            seen, result = self.switch("launch-old-1", probe=lambda: live[0])
        return seen, result, closes

    def test_a_goal_first_predecessor_whose_pane_survives_its_close_holds_the_ticket(self):
        seen, result, closes = self.goal_first_switch(pane_survives_close=True)
        self.assertEqual((seen, self.orca.workers, closes[:1]), ([], [], ["term_old_1"]))
        self.assertEqual(self.leases()[0].session.dispatch, "launch-old-1")
        self.assertIn((1, "predecessor close unconfirmed"), self.held(result))
        self.assertEqual([worker["exited_at"] for worker in self.accounts.reservations(seats.replacements)
                          if worker["dispatch"] == "launch-old-1"], [None])

    def test_a_goal_first_predecessor_confirmed_gone_is_replaced(self):
        seen, _, closes = self.goal_first_switch(pane_survives_close=False)
        self.assertEqual((seen, closes[:1]), ([False], ["term_old_1"]))
        [lease] = self.leases()
        self.assertEqual((lease.session.account, lease.restarts), ("acct-mac-2", 1))

    def test_a_lost_worker_whose_close_failed_and_terminal_is_connected_holds_the_ticket(self):
        self.orca.harness["ctx_old_1"] = {"worker": {"state": "lost"}, "terminal": {"connected": True}}
        with patch.object(self.orca, "stop_worker", side_effect=OrcaError("no answer")):
            seen, result = self.switch("ctx_old_1")
        self.assertEqual((seen, self.orca.workers), ([], []))
        self.assertEqual(self.leases()[0].session.dispatch, "ctx_old_1")
        self.assertIn((1, "predecessor close unconfirmed"), self.held(result))

    def test_a_launched_predecessor_without_stop_evidence_holds_the_ticket(self):
        self.launched_lease()
        seen, result = self.switch("launch-old-1")
        self.assertEqual((seen, self.orca.workers), ([], []))
        self.assertEqual(self.leases()[0].session.dispatch, "launch-old-1")
        self.assertIn(1, [issue for issue, _ in self.held(result)])
