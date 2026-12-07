import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from fleet.store import LeaseExists, LeaseSession, open_project, seats
from fleet.store.accounts import AccountsStore
from fleet.store.events import RETENTION, ProjectEvents

FIELDS = ("issue", "role", "kind", "route", "account", "dispatch", "text")


def logged(database):
    return [tuple(event[name] for name in FIELDS) for event in ProjectEvents(database, "team/project").page(0, 1000)]


class EventLogTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = directory / "project.sqlite3"
        self.log = ProjectEvents(self.database, "team/project")
        self.now = 1000
        self.store = self.enterContext(open_project(self.database, clock=lambda: self.now))
        self.session = LeaseSession("one", "pane-one", "mac", "seat-one", "claude/opus/medium", "normal")

    def open(self, issue=7, role="coder", log="started", session=None):
        self.store.open_lease(issue, role, repository="team/project", stage="Coding", session=session or self.session,
                              log=log)

    def test_each_lease_write_logs_its_event_once_with_ticket_role_route_and_account(self):
        self.open()
        moved = replace(self.session, dispatch="two", terminal="pane-two", account="seat-two")
        self.store.replace_session(7, "coder", moved, log=("handed_off", "from seat-one"))
        lease, = self.store.list_leases()
        third = replace(moved, dispatch="three", terminal="pane-three")
        self.assertTrue(self.store.restart_session(lease, third, log="restarted"))
        self.store.promote_coder(7, replace(third, dispatch="four", tier="hard"), 1, "stuck", log="handed_off")
        self.store.record_event(7, "coder", third, ("moved", "5-hour 90%"))
        self.assertTrue(self.store.delete_lease(7, "coder", log="ended"))
        self.assertEqual(logged(self.database), [
            (7, "coder", "started", "claude/opus/medium", "seat-one", "one", ""),
            (7, "coder", "handed_off", "claude/opus/medium", "seat-two", "two", "from seat-one"),
            (7, "coder", "restarted", "claude/opus/medium", "seat-two", "three", ""),
            (7, "coder", "handed_off", "claude/opus/medium", "seat-two", "four", ""),
            (7, "coder", "moved", "claude/opus/medium", "seat-two", "three", "5-hour 90%"),
            (7, "coder", "ended", "claude/opus/medium", "seat-two", "four", ""),
        ])

    def test_refused_writes_log_nothing(self):
        self.open()
        lease, = self.store.list_leases()
        with self.assertRaises(LeaseExists):
            self.open(session=replace(self.session, dispatch="late"))
        stale = replace(lease, restarts=lease.restarts + 1)
        self.assertFalse(self.store.restart_session(stale, replace(self.session, dispatch="two"), log="restarted"))
        self.assertFalse(self.store.delete_lease(7, "reviewer", log="verdict_posted"))
        self.assertFalse(self.store.delete_lease(7, "coder", session=replace(self.session, dispatch="x"), log="released"))
        with self.assertRaises(ValueError):
            self.store.record_event(7, "coder", self.session, "prompted")
        self.assertEqual([row[2] for row in logged(self.database)], ["started"])

    def test_each_project_keeps_its_own_log(self):
        other = self.enterContext(open_project(self.database.with_name("other.sqlite3"), clock=lambda: self.now))
        self.open()
        other.open_lease(9, "coder", repository="team/other", stage="Coding", session=self.session, log="started")
        mine = self.log.page(0)
        theirs = ProjectEvents(self.database.with_name("other.sqlite3"), "team/other").page(0)
        self.assertEqual([(row["repository"], row["issue"]) for row in mine], [("team/project", 7)])
        self.assertEqual([(row["repository"], row["issue"]) for row in theirs], [("team/other", 9)])
        self.assertEqual(ProjectEvents(self.database.with_name("missing.sqlite3"), "team/none").page(0), [])

    def test_since_paging_is_stable_and_newest_last(self):
        for issue in range(1, 8):
            self.open(issue)
        ids = [row["id"] for row in self.log.page(0, 1000)]
        self.assertEqual(ids, sorted(ids))
        pages, since = [], 0
        while batch := self.log.page(since, 3):
            pages.append([row["issue"] for row in batch])
            since = batch[-1]["id"]
            if len(pages) < 3:
                self.open(100 + len(pages))
        self.assertEqual(pages[:3], [[1, 2, 3], [4, 5, 6], [7, 101, 102]])
        self.assertEqual([row["issue"] for row in self.log.page(None, 2)], [row["issue"] for row in self.log.page(0)][-2:])

    def test_events_older_than_seven_days_are_pruned(self):
        self.open(1)
        self.now += RETENTION + 1
        self.open(2)
        self.log.prune(self.now)
        self.assertEqual([row["issue"] for row in self.log.page(0)], [2])

    def test_a_worker_exit_is_logged_once_to_its_projects_logged(self):
        accounts = AccountsStore(self.database.parent / "accounts.sqlite3")
        accounts.reservations(lambda connection: connection.execute(
            "INSERT INTO seat_reservations (request, agent, account, route, slot, dispatch, reserved_at) "
            "VALUES ('r', 'claude', 'seat-one', 'claude/opus/medium', ?, 'gone', 1)",
            (json.dumps([str(self.database.resolve()), 7, "reviewer"]),)))
        for dispatch, at in (("gone", 50), ("gone", 60), ("unslotted", 60)):
            accounts.reservations(seats.record_exit, dispatch, at)
        self.assertEqual(logged(self.database),
                         [(7, "reviewer", "worker_exited", "claude/opus/medium", "seat-one", "gone", "")])


if __name__ == "__main__":
    unittest.main()
