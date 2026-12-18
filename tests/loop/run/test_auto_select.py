from dataclasses import replace

from fleet.store import execution, open_project
from tests.test_auto_select import fingerprint, plan_rows
from tests.test_ticket_plan import feature, issue

from .support import LoopCase


class LoopAutoSelectTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.tracking.rows = plan_rows(feature(), issue(11, "[Auth] Add column"))
        with open_project(self.project.database) as store:
            execution.update(store, 0, "running", [])

    def add_ticket(self):
        self.tracking.rows = plan_rows(feature(), issue(11, "[Auth] Add column"), issue(12, "[Auth] Add field"))
        return fingerprint(self.tracking.rows, 12)

    def snapshot(self):
        with open_project(self.project.database) as store:
            return execution.snapshot(store), execution.sightings(store)

    def test_a_ticket_created_after_the_first_check_is_selected(self):
        self.check()
        (revision, _, choices), seen = self.snapshot()
        self.assertEqual((revision, choices, sorted(seen)), (1, {}, [11]))
        key = self.add_ticket()
        self.check()
        (revision, mode, choices), seen = self.snapshot()
        self.assertEqual((revision, mode, choices), (2, "running", {12: (key, True, 0)}))
        self.assertEqual(sorted(seen), [11, 12])
        self.check()
        self.assertEqual(self.snapshot()[0][0], 2)

    def test_a_paused_loop_or_a_project_that_turned_it_off_selects_nothing(self):
        self.check()
        self.add_ticket()
        self.loop.paused = True
        self.check()
        self.assertEqual(self.snapshot()[0][2], {})
        self.loop.paused = False
        self.loop.projects = [replace(self.project, auto_select=False)]
        self.check()
        (_, _, choices), seen = self.snapshot()
        self.assertEqual((choices, sorted(seen)), ({}, [11, 12]))
