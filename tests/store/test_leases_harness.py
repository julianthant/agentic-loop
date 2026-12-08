import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fleet.loop.decide.liveness import liveness_action
from fleet.store import LeaseSession, SessionMismatch, open_project

HARNESS = {"liveness": "live", "activity": "working", "output_at": 1500.0, "observed_at": 1600.0}


class HarnessLeaseTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "project.sqlite3"
        self.now = 1000
        self.store = self.enterContext(open_project(self.path, clock=lambda: self.now))
        self.session = LeaseSession("start", "pane-one", "host-one", "seat-one", "route-one", "normal")
        self.store.open_lease(42, "coder", repository="example/project", stage="coding", session=self.session)

    def lease(self):
        return self.store.list_leases()[0]

    def event(self, kind, **fields):
        self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one", event={"kind": kind, **fields})

    def test_orca_observations_keep_data_without_moving_the_heartbeat(self):
        self.store.mark_prompted(42, "coder")
        self.store.record_harness(self.lease(), HARNESS)
        lease = self.lease()
        self.assertEqual(lease.harness, HARNESS)
        self.assertEqual((lease.updated_at, lease.prompted_at), (1000, 1000))
        self.store.record_harness(lease, {**HARNESS, "liveness": "exited", "observed_at": 1400.0})
        self.assertEqual(self.lease().harness, HARNESS)

    def test_an_observation_of_a_replaced_session_is_dropped(self):
        old = self.lease()
        self.store.replace_session(42, "coder", replace(self.session, dispatch="next", terminal="pane-two"))
        self.store.record_harness(old, HARNESS)
        self.assertIsNone(self.lease().harness)
        with self.assertRaises(SessionMismatch):
            self.event("prompt")
        self.assertEqual(self.lease().updated_at, 1000)

    def test_hooks_keep_tool_deadlines_across_observations_and_a_database_reopen(self):
        self.event("prompt")
        self.now = 1200
        self.event("tool-start", id="first", timeout=3600)
        self.now = 1300
        self.event("tool-start", id="first", timeout=3600)
        self.event("tool-start", id="second", timeout=150)
        self.store.record_harness(self.lease(), HARNESS)
        with open_project(self.path) as reopened:
            self.assertEqual(reopened.list_leases()[0].harness["turn"]["tools"], {"first": 4800, "second": 1450})
        self.event("tool-end", id="second")
        self.assertEqual(self.lease().harness["turn"]["tools"], {"first": 4800})
        self.event("tool-end", id="first")
        self.assertEqual(self.lease().harness["turn"], {"phase": "generating", "at": 1300, "tools": {}})
        self.event("stop")
        self.event("tool-end", id="first")
        self.assertEqual(self.lease().harness["turn"], {"phase": "idle", "at": 1300, "tools": {}})

    def test_interrupt_cannot_mark_a_new_call_from_an_old_snapshot(self):
        self.event("tool-start", id="first", timeout=60)
        seen = self.lease()
        self.event("tool-end", id="first")
        self.event("tool-start", id="next", timeout=60)
        self.store.mark_interrupted(seen)
        self.assertNotIn("interrupted_at", self.lease().harness["turn"])
        self.store.mark_interrupted(self.lease())
        self.assertEqual(self.lease().harness["turn"]["interrupted_at"], 1000)

    def test_answering_the_loop_without_a_tool_does_not_rearm_the_prompt(self):
        self.event("stop")
        self.assertEqual(liveness_action(self.lease(), self.now, 600, 900), "prompt")
        self.store.mark_prompted(42, "coder")
        self.now += 60
        self.event("prompt")
        self.event("stop")
        self.assertIsNone(liveness_action(self.lease(), self.now, 600, 900))
        self.event("prompt")
        self.event("tool-start", id="work", timeout=60)
        self.event("tool-end", id="work")
        self.event("stop")
        self.assertEqual(liveness_action(self.lease(), self.now, 600, 900), "prompt")

    def test_idle_coder_keeps_an_occupied_test_slot_until_death(self):
        owner = {"dispatch": "start", "terminal": "pane-one"}
        second = replace(self.session, dispatch="next", terminal="pane-two")
        self.store.open_lease(43, "coder", repository="example/project", stage="coding", session=second)
        request = {"action": "take", "capacity": 1, "cutoff": self.now - 900}
        self.assertTrue(self.store.change_test_slot(42, owner=owner, **request))
        self.event("stop")
        self.store.expire_test_slots(request["cutoff"])
        self.assertEqual([row["issue"] for row in self.store.list_test_slots()], [42])
        second_owner = {"dispatch": second.dispatch, "terminal": second.terminal}
        self.assertTrue(self.store.change_test_slot(42, owner=owner, **(request | {"capacity": False})))
        self.assertFalse(self.store.change_test_slot(43, owner=second_owner, **(request | {"capacity": False})))
        self.store.record_harness(self.lease(), {"liveness": "exited", "observed_at": self.now})
        self.store.expire_test_slots(request["cutoff"])
        self.assertTrue(self.store.change_test_slot(43, owner=second_owner, **request))

    def test_a_long_tool_keeps_its_test_slot_until_its_deadline(self):
        owner = {"dispatch": "start", "terminal": "pane-one"}
        self.event("tool-start", id="long", timeout=3600)
        self.now = 2000
        self.assertTrue(self.store.change_test_slot(42, action="take", owner=owner, capacity=True, cutoff=1100))
        self.store.expire_test_slots(1100)
        self.assertEqual([row["issue"] for row in self.store.list_test_slots()], [42])
        self.now = 4600
        self.store.expire_test_slots(3700)
        self.assertEqual(self.store.list_test_slots(), [])

    def test_every_session_change_forgets_the_old_observation(self):
        transfers = {
            "replace": lambda lease: self.store.replace_session(42, "coder", replace(self.session, dispatch="r")),
            "restart": lambda lease: self.store.restart_session(lease, replace(self.session, dispatch="s")),
            "promote": lambda lease: self.store.promote_coder(42, replace(self.session, dispatch="p", tier="hard"),
                                                              1, "reason"),
        }
        for name, transfer in transfers.items():
            with self.subTest(name):
                self.store.record_harness(self.lease(), HARNESS)
                transfer(self.lease())
                self.assertIsNone(self.lease().harness)

    def test_a_version_four_database_gains_the_harness_column(self):
        self.store = None
        path = self.path.parent / "old.sqlite3"
        with open_project(path) as fresh:
            connection = fresh._connection
            connection.execute("DROP TRIGGER inherit_live_custody")
            connection.execute("ALTER TABLE leases DROP COLUMN harness")
            connection.execute("PRAGMA user_version = 4")
            connection.commit()
        with open_project(path) as store:
            store.open_lease(1, "coder", repository="example/project", stage="coding", session=self.session)
            self.assertIsNone(store.list_leases()[0].harness)


if __name__ == "__main__":
    unittest.main()
