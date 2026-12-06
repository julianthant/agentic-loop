import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fleet.store import LeaseSession, open_project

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

    def test_an_observation_is_recorded_and_raises_the_lease_to_its_fresh_time(self):
        self.store.mark_prompted(42, "coder")
        self.store.record_harness(self.lease(), HARNESS, 1500.0)
        lease = self.lease()
        self.assertEqual(lease.harness, HARNESS)
        self.assertEqual((lease.updated_at, lease.prompted_at), (1500.0, None))

    def test_an_observation_never_lowers_the_lease_or_clears_an_older_prompt(self):
        self.now = 2000
        self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one")
        self.store.mark_prompted(42, "coder")
        self.store.record_harness(self.lease(), HARNESS, 1500.0)
        self.store.record_harness(self.lease(), HARNESS, None)
        self.assertEqual((self.lease().updated_at, self.lease().prompted_at), (2000, 2000))

    def test_an_observation_of_a_replaced_session_is_dropped(self):
        old = self.lease()
        self.store.replace_session(42, "coder", replace(self.session, dispatch="next", terminal="pane-two"))
        self.store.record_harness(old, HARNESS, 1500.0)
        self.assertIsNone(self.lease().harness)
        self.assertEqual(self.lease().updated_at, 1000)

    def test_interrupts_count_once_per_observed_interrupt_and_a_renewal_resets_the_streak(self):
        self.store.record_harness(self.lease(), HARNESS, None)
        seen = self.lease()
        self.now = 1100
        self.store.mark_interrupted(seen)
        self.store.mark_interrupted(seen)
        self.assertEqual(self.lease().harness, {**HARNESS, "hangs": 1, "interrupted_at": 1100})
        self.now = 1200
        self.store.mark_interrupted(self.lease())
        self.assertEqual(self.lease().harness["hangs"], 2)
        self.store.record_harness(self.lease(), HARNESS, None)
        self.assertEqual(self.lease().harness["hangs"], 2)
        self.store.update_lease(42, "coder", dispatch="start", terminal="pane-one")
        self.assertNotIn("hangs", self.lease().harness)

    def test_every_session_change_forgets_the_old_observation(self):
        transfers = {
            "replace": lambda lease: self.store.replace_session(42, "coder", replace(self.session, dispatch="r")),
            "restart": lambda lease: self.store.restart_session(lease, replace(self.session, dispatch="s")),
            "promote": lambda lease: self.store.promote_coder(42, replace(self.session, dispatch="p", tier="hard"),
                                                              1, "reason"),
        }
        for name, transfer in transfers.items():
            with self.subTest(name):
                self.store.record_harness(self.lease(), HARNESS, None)
                transfer(self.lease())
                self.assertIsNone(self.lease().harness)

    def test_a_version_four_database_gains_the_harness_column(self):
        self.store = None
        path = self.path.parent / "old.sqlite3"
        with open_project(path):
            pass
        with sqlite3.connect(path) as connection:
            connection.execute("ALTER TABLE leases DROP COLUMN harness")
            connection.execute("PRAGMA user_version = 4")
        with open_project(path) as store:
            store.open_lease(1, "coder", repository="example/project", stage="coding", session=self.session)
            self.assertIsNone(store.list_leases()[0].harness)


if __name__ == "__main__":
    unittest.main()
