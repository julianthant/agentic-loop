import tempfile
import unittest
from pathlib import Path

from fleet.store import open_project

REPO = "example/project"
COLUMNS = ("repository, issue, state, head_sha, branch, worktree, ci_rounds, tier, updated_at, host, dispatch, "
           "terminal, blocked")


class LandingSlotTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.db"

    def add(self, issue, state="push", ready=1.0):
        with open_project(self.path) as store, store._connection as db:
            db.execute(f"INSERT INTO tickets ({COLUMNS}) VALUES (?, ?, ?, ?, ?, '/w', 0, 'normal', ?, 'mac', 'd', 't', NULL)",
                       (REPO, issue, state, f"{issue}" * 40, f"task/{issue}", ready))

    def take(self, issue):
        with open_project(self.path) as store:
            return store.take_landing_slot(store.ticket_round(REPO, issue))

    def slot(self):
        with open_project(self.path) as store:
            return store.landing_slot()

    def release(self, issue):
        with open_project(self.path) as store:
            store.release_landing_slot(REPO, issue)

    def update(self, issue, **fields):
        with open_project(self.path) as store, store._connection as db:
            for name, value in fields.items():
                db.execute(f"UPDATE tickets SET {name} = ? WHERE issue = ?", (value, issue))

    def test_one_holder_takes_the_slot_and_waiters_follow_in_ready_order(self):
        self.add(1, ready=5.0)
        self.add(2, ready=7.0)
        self.add(3, ready=6.0)
        self.assertTrue(self.take(1))
        self.assertFalse(self.take(2))
        self.assertFalse(self.take(3))
        self.assertEqual(self.slot(), [(REPO, 1, True), (REPO, 3, False), (REPO, 2, False)])
        self.release(1)
        self.assertFalse(self.take(2))
        self.assertTrue(self.take(3))
        self.assertEqual(self.slot(), [(REPO, 3, True), (REPO, 2, False)])

    def test_slot_clock_starts_on_acquisition_and_survives_retries(self):
        self.add(1)
        self.add(2)
        self.assertTrue(self.take(1))
        self.assertFalse(self.take(2))
        self.release(1)
        with open_project(self.path, clock=lambda: 5000) as store:
            self.assertEqual(store.landing_snapshot(REPO)[0], {2: None})
            self.assertTrue(store.take_landing_slot(store.ticket_round(REPO, 2)))
        self.assertTrue(self.take(2))
        with open_project(self.path) as store:
            self.assertEqual(store.landing_snapshot(REPO)[0], {2: 5000})

    def test_take_and_release_repeat_safely_across_a_restart(self):
        self.add(1)
        self.add(2, ready=2.0)
        self.assertTrue(self.take(1))
        self.assertTrue(self.take(1))
        self.assertFalse(self.take(2))
        self.assertFalse(self.take(2))
        self.assertEqual(self.slot(), [(REPO, 1, True), (REPO, 2, False)])
        self.release(1)
        self.release(1)
        self.assertTrue(self.take(2))
        self.assertTrue(self.take(2))
        self.assertEqual(self.slot(), [(REPO, 2, True)])

    def test_a_round_outside_push_or_blocked_cannot_take_the_slot(self):
        self.add(1, state="landing")
        self.add(2)
        self.update(2, blocked="held")
        self.assertFalse(self.take(1))
        self.assertFalse(self.take(2))
        self.assertEqual(self.slot(), [])

    def test_the_holder_keeps_the_slot_through_landing_and_back_to_push(self):
        self.add(1)
        self.assertTrue(self.take(1))
        self.update(1, state="landing")
        self.update(1, state="push")
        self.assertEqual(self.slot(), [(REPO, 1, True)])

    def test_blocks_retries_and_closes_release_the_slot(self):
        releases = ({"state": "landing_retry"}, {"blocked": "Landing CI ended with cancelled."}, None)
        for index, release in enumerate(releases):
            with self.subTest(release=release):
                self.path = self.path.with_name(f"release-{index}.db")
                self.add(1)
                self.add(2, ready=2.0)
                self.assertTrue(self.take(1))
                self.assertFalse(self.take(2))
                self.update(1, state="landing")
                self.assertEqual(self.slot(), [(REPO, 1, True), (REPO, 2, False)])
                if release is None:
                    with open_project(self.path) as store:
                        store.forget_ticket_round(REPO, 1)
                else:
                    self.update(1, **release)
                self.assertTrue(self.take(2))
                self.assertEqual(self.slot(), [(REPO, 2, True)])
                with open_project(self.path) as store, store._connection as db:
                    db.execute("DELETE FROM tickets")
                self.assertEqual(self.slot(), [])

    def test_existing_holder_gets_a_fresh_interval_on_upgrade(self):
        self.add(1)
        self.add(2)
        self.assertTrue(self.take(1))
        self.assertFalse(self.take(2))
        with open_project(self.path) as store, store._connection as db:
            db.execute("ALTER TABLE landing_slot DROP COLUMN held_at")
        with open_project(self.path, clock=lambda: 6000) as store:
            self.assertEqual(store.landing_snapshot(REPO)[0], {1: 6000, 2: None})
        self.assertEqual(self.slot(), [(REPO, 1, True), (REPO, 2, False)])

    def test_upgrade_from_version_7_adds_the_slot(self):
        self.add(1)
        with open_project(self.path) as store, store._connection as db:
            for name in ("landing_slot_forget", "landing_slot_leave"):
                db.execute(f"DROP TRIGGER {name}")
            db.execute("DROP TABLE landing_slot")
            db.execute("PRAGMA user_version = 7")
        self.assertTrue(self.take(1))
        with open_project(self.path) as store, store._connection as db:
            db.execute("UPDATE landing_clock SET released_at = 1")
        self.update(1, state="landing_retry")
        self.assertEqual(self.slot(), [])

    def test_unheld_snapshot_keeps_release_time_and_ready_order_across_restarts(self):
        self.add(1)
        self.add(2, ready=7)
        self.add(3, ready=6)
        self.assertTrue(self.take(1))
        self.assertFalse(self.take(2))
        self.assertFalse(self.take(3))
        with open_project(self.path) as store, store._connection as db:
            db.execute("UPDATE landing_clock SET released_at = 1")
        self.update(1, state="landing_retry")
        with open_project(self.path) as store:
            times, released = store.landing_snapshot(REPO)
            self.assertEqual(list(times.items()), [(3, None), (2, None)])
            self.assertGreater(released, 7)
        self.release(2)
        with open_project(self.path) as store:
            self.assertEqual(store.landing_snapshot(REPO), ({3: None}, released))
