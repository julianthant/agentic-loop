import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from fleet.cli import main
from fleet.store import open_project
from tests.store.test_landing_batch import MEMBERS, REPO

SETTINGS = {"landing_mode": "batch", "landing_batch_prefix": "landing/batch/", "landing_batch_workflow": "batch.yml"}
BATCH = {"mode": "batch", "phase": "steady", "base": "main", "settings": SETTINGS}


class LandingStatusTest(unittest.TestCase):
    def status(self):
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(["landing", "status", "--db", str(self.path)]), 0)
        return json.loads(output.getvalue())

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.sqlite3"

    def test_missing_and_interrupted_batch_are_read_only(self):
        self.assertEqual(self.status()["stage"], "empty")
        self.assertFalse(self.path.exists())
        with open_project(self.path) as store:
            batch = store.start_batch(REPO, "a" * 40, MEMBERS, "cut")
            saved = store.update_batch(batch, stage="interrupted", operation="open-1",
                                       blockers=["lost reply"], run=72)
        self.assertEqual(self.status(), saved)
        with open_project(self.path) as store:
            self.assertEqual(store.landing_batch(), saved)
            self.assertTrue(store.finish_batch(saved))
        self.assertEqual(self.status()["stage"], "empty")

    def save(self, repo, **changes):
        with open_project(self.path) as store:
            store.change_landing_mode(store.landing_mode(repo), repo, idle=False, **changes)

    def test_status_shows_the_active_mode_and_refuses_two(self):
        for owner, stale in ((REPO, REPO.upper()), (REPO.upper(), REPO)):
            with self.subTest(owner=owner):
                self.save(owner, **BATCH)
                self.save(stale, mode="serial", phase="draining")
                view = self.status()["landing"]
                self.assertEqual((view["repository"], view["mode"]), (owner, "batch"))
                self.save(stale, **BATCH)
                with redirect_stderr(StringIO()) as error:
                    self.assertEqual(main(["landing", "status", "--db", str(self.path)]), 1)
                self.assertIn("more than one saved landing mode", error.getvalue())

    def test_an_unrelated_drain_beside_a_batch_is_ambiguous(self):
        self.save(REPO, **BATCH)
        for other in ("aaa-org/other", "zzz-org/other"):
            with self.subTest(other=other):
                self.save(other, phase="draining")
                with redirect_stderr(StringIO()) as error:
                    self.assertEqual(main(["landing", "status", "--db", str(self.path)]), 1)
                self.assertIn("more than one saved landing mode", error.getvalue())
                self.save(other, phase="steady")
                self.assertEqual(self.status()["landing"]["repository"], REPO)

    def test_serial_status_does_not_upgrade_the_database(self):
        with open_project(self.path) as store, store._connection as db:
            db.execute("DROP TABLE landing_batches")
            db.execute("INSERT INTO landing_slot VALUES (?, 7, 1, 1, 2)", (REPO,))
            db.commit()
            view = self.status()
            self.assertEqual(view["stage"], "serial")
            self.assertEqual(view["members"], [{"issue": 7}])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='landing_batches'").fetchone())
