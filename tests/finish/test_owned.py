from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fleet.finish.owned import remove_rows
from fleet.orca import OrcaError
from fleet.store import open_project


class RemovalTest(TestCase):
    def test_a_competing_claim_only_blocks_dependent_checkout_resources(self):
        database = Path(self.enterContext(TemporaryDirectory())) / "project.sqlite3"
        project = SimpleNamespace(database=database)
        with open_project(database) as store:
            store.record_owned(1, "terminal", "mac", "busy")
            store.record_owned(1, "terminal", "mac", "other")
            store.own_worktree(1, "mac", "/task", "task/a")
            store.record_owned(1, "terminal", "offline", "away")
        with patch("fleet.loop.run.ownership.guarded_close",
                   side_effect=[OrcaError("worker identity has a competing claim"), None]) as close:
            results = remove_rows(project, 1, lambda row: ("task/a", None), {"mac": object()}, {"offline"}, act=True)
        self.assertEqual([call.args[1] for call in close.call_args_list], ["busy", "other"])
        self.assertIn(("removed terminal other", False), results)
        self.assertIn(("keep terminal away: host offline is unavailable", True), results)
        self.assertEqual(sum("competing claim" in message for message, _ in results), 3)
        with open_project(database) as store:
            self.assertEqual({row.identity for row in store.owned(1)}, {"busy", "away", "/task", "task/a"})
