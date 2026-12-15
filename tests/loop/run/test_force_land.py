from unittest.mock import patch

from fleet.loop.run.force_land import force_land
from fleet.store import open_project

from .support import REPO
from .test_landing import LandingCase
from .test_landing_slot import COLUMNS


class ForceLandTest(LandingCase):
    def setUp(self):
        super().setUp()
        self.push(self.reviewed)
        self.draft("BLOCKED")
        self.pr.update(state="OPEN", mergeable="MERGEABLE")
        self.row = self.tracking.rows[0]
        self.row["comments"] = []

    def force(self):
        return force_land(self.project, self.tracking, self.orcas, 1, "Checks unavailable")

    def test_busy_slot_refuses_before_writes(self):
        with open_project(self.project.database) as store, store._connection as db:
            db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, 2, 'push', ?, 'task/b', '/gone', 0, 'normal', "
                       "1, 'gone', 'ctx-2', 'term-2', NULL)", (REPO, "2" * 40))
        with open_project(self.project.database) as store:
            self.assertTrue(store.take_landing_slot(store.ticket_round(REPO, 2)))
        with self.assertRaisesRegex(RuntimeError, "landing slot"):
            self.force()
        self.assertEqual(self.writes, [])
        with open_project(self.project.database) as store:
            self.assertEqual(store.landing_slot(), [(REPO, 2, True)])

    def test_forced_merge_finishes_the_round_and_card_and_releases_slot(self):
        def write(verb, number, *args):
            with open_project(self.project.database) as store:
                self.assertEqual(store.landing_slot(), [(REPO, 1, True)])
            if verb == "merge":
                self.assertIn("Closes #1", self.pr["body"])
                self.pr["state"] = "MERGED"

        with patch("fleet.github.landing.LandingPulls.cli", side_effect=write), \
                patch("fleet.github.client.GitHub.comment"), patch("fleet.finish.owned.remove_one") as remove:
            self.force()
        self.assertTrue(remove.called)
        self.assertEqual(self.row["card"]["status"]["name"], "Done")
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
            self.assertEqual(store.landing_slot(), [])

    def test_batch_reservation_excludes_force_land_even_for_its_own_member(self):
        with open_project(self.project.database) as store:
            batch = store.start_batch(REPO, self.base, [{"issue": 1, "head": self.reviewed}], "cut")
            with self.assertRaisesRegex(RuntimeError, "landing slot"):
                self.force()
            self.assertEqual(store.landing_batch(), batch)
        self.assertEqual(self.writes, [])
