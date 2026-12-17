import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fleet.store import LeaseSession, open_project

REPO = "example/project"
CODER = LeaseSession("ctx_coder", "coder-pane", "mac", "", "codex/sol/medium", "normal")


class OwnedMigrationTest(unittest.TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "old.sqlite3"

    def test_backfills_round_and_existing_terminals_and_records_new_replacements(self):
        first = replace(CODER, dispatch="ctx_first", terminal="first-pane")
        next_coder = replace(CODER, dispatch="ctx_next", terminal="next-pane", host="pc")
        with open_project(self.database) as old:
            old.open_lease(1, "coder", repository=REPO, stage="Coding", session=first)
            old.replace_session(1, "coder", CODER)
            old.open_lease(2, "coder", repository=REPO, stage="Coding", session=CODER)
            old.complete_round(REPO, 2, dispatch=CODER.dispatch, terminal=CODER.terminal,
                               branch="task/example", worktree="/checkouts/task", pushed="a" * 40)
            with old._connection as connection:
                connection.execute("DROP TRIGGER owned_lease_terminal")
                connection.execute("DROP TRIGGER owned_replacement_terminal")
                for table in ("leases", "tickets", "owned"):
                    connection.execute(f"DROP TRIGGER release_group_{table}")
                connection.execute("DROP TABLE ticket_groups")
                connection.execute("DROP TABLE owned")
                connection.execute("ALTER TABLE tickets DROP COLUMN reviewed_sha")
                connection.execute("ALTER TABLE tickets DROP COLUMN landing_base")

        with open_project(self.database) as migrated:
            self.assertCountEqual([(row.kind, row.host, row.identity) for row in migrated.owned(1)], [
                ("terminal", "mac", "first-pane"), ("terminal", "mac", "coder-pane"),
            ])
            self.assertCountEqual([(row.kind, row.host, row.identity) for row in migrated.owned(2)], [
                ("terminal", "mac", "coder-pane"),
                ("worktree", "mac", "/checkouts/task"),
                ("local_branch", "mac", "task/example"),
                ("remote_branch", "", "task/example"),
            ])
            migrated.replace_session(1, "coder", next_coder)
            migrated.delete_lease(1, "coder")
            migrated.open_lease(3, "coder", repository=REPO, stage="Coding", session=CODER)
            migrated.delete_lease(3, "coder")

        with open_project(self.database) as reopened:
            self.assertCountEqual([(row.host, row.identity) for row in reopened.owned(1)], [
                ("mac", "first-pane"), ("mac", "coder-pane"), ("pc", "next-pane"),
            ])
            [resource] = reopened.owned(3)
            self.assertEqual((resource.kind, resource.identity), ("terminal", "coder-pane"))
