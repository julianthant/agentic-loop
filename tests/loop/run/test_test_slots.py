from fleet.loop.decide import DEAD_AGE
from fleet.store import open_project
from fleet.tracking.api import Project, Tracking
from fleet.tracking.api.test_slots import write_test_slot
from tests.loop.run.support import LoopCase, REPO


class TestSlotExpirationTest(LoopCase):
    def test_loop_releases_dead_coder_slot_even_when_paused(self):
        self.open_lease(age=0)
        session = self.leases()[0].session
        owner = {"dispatch": session.dispatch, "terminal": session.terminal}
        tracking = Tracking({REPO: Project(self.project.database)}, self.tracking, test_slot_cap=1)
        self.assertTrue(write_test_slot(tracking, REPO, 1, {"action": "take", **owner})["granted"])
        self.loop.paused = True
        self.clock.now += DEAD_AGE - 1
        self.check()
        self.assertEqual(len(tracking.test_slots()["holders"]), 1)

        self.clock.now += 1
        self.check()
        self.assertEqual(tracking.test_slots()["holders"], [])
        self.assertEqual(len(self.leases()), 1)
        with open_project(self.project.database, clock=self.clock) as store:
            store.update_lease(1, "coder", **owner)
        self.assertEqual(tracking.test_slots()["holders"], [])
