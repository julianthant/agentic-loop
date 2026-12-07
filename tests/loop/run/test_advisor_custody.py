from dataclasses import replace
from pathlib import Path

from fleet.store import LeaseSession, open_project
from tests.cli import test_advise


class AdvisorCustodyTest(test_advise.AdviseCase):
    def test_replacing_an_expired_advisor_waits_before_stopping_it(self):
        self.assertEqual(self.ask("first")[0], 0)
        recorded = self.tracking.lease("advisor")
        recorded["updated_at"] = 0
        outgoing = LeaseSession(**recorded["session"])
        earlier = replace(outgoing, dispatch="ctx_earlier_advisor", terminal="term_earlier_advisor")

        with open_project(Path(self.config) / "project.sqlite3") as store:
            store.open_lease(14, "advisor", repository=recorded["repository"], stage="Advising", session=earlier)
            store.hold_answer("msg_advisor", earlier.dispatch, "Consider the two alternatives.")
            store.replace_session(14, "advisor", outgoing, previously=earlier)
            self.assertIsNotNone(store.take_late("msg_advisor"))

        code, output = self.ask("second")
        self.assertNotEqual(code, 0, output)
        self.assertIn("unsettled question delivery", output)
        self.assertIs(self.tracking.lease("advisor"), recorded)
        self.assertEqual(self.orca.stopped, [])
        self.assertTrue(self.checkout.is_dir())
        self.assertEqual(len(self.orca.starts), 1)
