import json
import tempfile
import unittest
from pathlib import Path

from fleet.store import LeaseSession, open_project


class WakeMigrationTest(unittest.TestCase):
    def test_upgrade_preserves_consumed_and_pending_rulings_without_the_slot(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.db"
        session = LeaseSession("start", "pane", "host", "seat", "route", "normal")
        with open_project(path) as store:
            store.open_lease(1, "coder", repository="example/project", stage="coding", session=session)
            store.note_step(1, "coder", "start", "pane", "Waiting on: operator")
            store.update_lease(1, "coder", dispatch="start", terminal="pane", event={"kind": "stop"})
            [lease] = store.list_leases()
            harness = lease.harness
            harness["turn"].update(answer_ruling=12, answer_prompt=None, answer_claim="old", answers_waiting=0)
            store.save_backstop(lease, {"wait": {"ruled": [11], "claims": {"old": 11}}})
            with store._connection as db:
                db.execute("UPDATE leases SET harness = ?", (json.dumps(harness),))
                db.execute("DROP TABLE answer_wakes")
                db.execute("PRAGMA user_version = 6")
        with open_project(path) as store:
            [lease] = store.list_leases()
            self.assertEqual(set(lease.harness["turn"]), {"phase", "at", "tools"})
            self.assertEqual(store.backstop(1, "normal")["wait"], {})
            self.assertEqual(store.ruling_ids(lease), {11, 12})
            token = store.claim_answer_prompt(lease)
            self.assertIsNotNone(token)
            store.finish_answer_prompt(token, sent=True)
            self.assertIsNone(store.claim_answer_prompt(store.list_leases()[0]))
