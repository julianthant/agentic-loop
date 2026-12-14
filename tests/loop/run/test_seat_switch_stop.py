from unittest.mock import patch

from fleet.store import LeaseSession, open_project

from .support import REPO, ROUTE
from .test_switch_jobs import SwitchCase


class SeatSwitchStopTest(SwitchCase):
    def switch(self, old):
        start = self.orca.start_worker
        seen = []

        def start_after_stop(**fields):
            prepare = fields["before_start"]

            def observed():
                prepared = prepare()
                seen.append((self.orca.harness.get(old) or {}).get("worker", {}).get("state"))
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

    def test_a_launched_predecessor_without_stop_evidence_holds_the_ticket(self):
        with open_project(self.project.database) as store:
            store.delete_lease(1, "coder", session=self.leases()[0].session)
            store.open_lease(1, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession("launch-old-1", "term_old_1", "mac", "acct-mac", ROUTE, "normal"))
        self.orca.harness["launch-old-1"] = {"worker": {"state": "ready"}}
        seen, result = self.switch("launch-old-1")
        self.assertEqual((seen, self.orca.workers), ([], []))
        self.assertEqual(self.leases()[0].session.dispatch, "launch-old-1")
        self.assertIn(1, [issue for issue, _ in self.held(result)])
