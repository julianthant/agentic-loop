import sqlite3
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from fleet.store import LeaseSession, open_project
from fleet.store.columns import known
from fleet.store.decisions import Decision, DecisionsStore
from fleet.store.review_attempts import ReviewAttempt
from fleet.store.verdicts import Verdict

REPO = "example/project"
CODER = LeaseSession("ctx_coder", "coder-pane", "mac", "", "codex/sol/medium", "normal")
NEWER = "added_by_newer_code"


@dataclass
class Pair:
    left: int
    right: int


class KnownTest(unittest.TestCase):
    def test_drops_columns_the_class_does_not_name(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        row = connection.execute("SELECT 1 AS left, 2 AS right, 3 AS failure, 4 AS resume_rounds").fetchone()
        self.assertEqual(Pair(**known(Pair, row)), Pair(1, 2))

    def test_every_row_dataclass_reads_a_row_with_an_unknown_column(self):
        for cls in (Verdict, ReviewAttempt, Decision):
            with self.subTest(cls=cls.__name__):
                connection = sqlite3.connect(":memory:")
                connection.row_factory = sqlite3.Row
                names = [name for name in cls.__dataclass_fields__] + [NEWER]
                row = connection.execute("SELECT " + ", ".join(f"1 AS {name}" for name in names)).fetchone()
                self.assertNotIn(NEWER, known(cls, row))
                cls(**known(cls, row))


class ProjectRowsTest(unittest.TestCase):
    def test_store_readers_ignore_a_column_added_by_newer_code(self):
        database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.sqlite3"
        with open_project(database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=CODER)
            store.complete_round(REPO, 1, dispatch=CODER.dispatch, terminal=CODER.terminal,
                                 branch="task/example", worktree="/checkouts/task", pushed="a" * 40)
            store.open_lease(2, "coder", repository=REPO, stage="Coding", session=CODER.__class__(
                "ctx_two", "pane-two", "mac", "", "codex/sol/medium", "normal"))
            with store._connection as connection:
                for table in ("tickets", "leases", "owned"):
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {NEWER} TEXT")
            self.assertEqual(store.ticket_round(REPO, 1).issue, 1)
            self.assertEqual(list(store.ticket_rounds(REPO)), [1])
            self.assertEqual([lease.issue for lease in store.list_leases()], [2])
            self.assertTrue(store.owned(1))

    def test_decisions_ignore_a_column_added_by_newer_code(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "decisions.sqlite3"
        store = DecisionsStore(path)
        store.add(Decision("m1", "question", "ctx_1", "Subject", "Body", 100))
        with sqlite3.connect(path) as connection:
            connection.execute(f"ALTER TABLE decisions ADD COLUMN {NEWER} TEXT")
        self.assertEqual([row.message_id for row in store.list_decisions()], ["m1"])
