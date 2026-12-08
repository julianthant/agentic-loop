import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

from fleet.store import LeaseExists, LeaseSession, SessionMismatch, open_project
from fleet.store.events import RETENTION, ProjectEvents, by_hand, confirm_exit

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
        fourth = replace(third, dispatch="four", tier="hard")
        self.store.promote_coder(7, fourth, 1, "stuck", log="handed_off")
        [lease] = self.store.list_leases()
        self.store.request_move(lease, "5-hour 90%")
        self.store.replace_session(7, "coder", replace(fourth, dispatch="five"), previously=fourth, log="handed_off")
        self.assertTrue(self.store.delete_lease(7, "coder", log="ended"))
        self.assertEqual(logged(self.database), [
            (7, "coder", "started", "claude/opus/medium", "seat-one", "one", ""),
            (7, "coder", "handed_off", "claude/opus/medium", "seat-two", "two", "from seat-one"),
            (7, "coder", "restarted", "claude/opus/medium", "seat-two", "three", ""),
            (7, "coder", "handed_off", "claude/opus/medium", "seat-two", "four", ""),
            (7, "coder", "moved", "claude/opus/medium", "seat-two", "five", "5-hour 90%"),
            (7, "coder", "ended", "claude/opus/medium", "seat-two", "five", ""),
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
            self.open(8, log="prompted")
        self.assertEqual([row[2] for row in logged(self.database)], ["started"])

    def test_a_replayed_handoff_logs_handed_off_once(self):
        self.open()
        successor = replace(self.session, dispatch="two", terminal="pane-two")
        for expected in (True, False):
            self.assertIs(self.store.replace_session(7, "coder", successor, previously=self.session,
                                                     log="handed_off"), expected)
        with self.assertRaises(SessionMismatch):
            self.store.replace_session(7, "coder", replace(successor, dispatch="three"), previously=self.session,
                                       log="handed_off")
        self.assertEqual([row[2] for row in logged(self.database)], ["started", "handed_off"])

    def test_a_replacement_whose_event_fails_keeps_the_old_owner(self):
        self.open()
        successor = replace(self.session, dispatch="two", terminal="pane-two")
        with self.assertRaises(ValueError):
            self.store.replace_session(7, "coder", successor, previously=self.session, log="bogus")
        with self.assertRaises(ValueError), self.store.owned_lease(7, "coder", dispatch="one", terminal="pane-one"):
            self.store.replace_session(7, "coder", successor, log="bogus")
        self.assertEqual(self.store.list_leases()[0].session, self.session)

    def test_two_identical_reroute_requests_log_once_when_the_worker_is_replaced(self):
        self.open()
        old = self.session
        target = replace(old, tier="hard")
        ready = Barrier(2, timeout=5)

        def reroute():
            with open_project(self.database) as store:
                ready.wait()
                return store.replace_session(7, "coder", target, previously=old, log=("rerouted", "to hard"))

        with ThreadPoolExecutor(max_workers=2) as workers:
            requests = [workers.submit(reroute) for _ in range(2)]
            self.assertCountEqual([request.result() for request in requests], [True, False])
        self.assertEqual([row[2] for row in logged(self.database)], ["started"])
        [lease] = self.store.list_leases()
        successor = replace(target, dispatch="successor", terminal="successor-pane")
        self.assertTrue(self.store.restart_session(lease, successor, log="restarted"))
        self.assertEqual([(row[2], row[5]) for row in logged(self.database)], [
            ("started", "one"), ("rerouted", "successor")])

    def test_manual_restart_consumes_an_older_reroute_intent_without_changing_existing_event_text(self):
        self.open()
        target = replace(self.session, tier="hard")
        self.store.replace_session(7, "coder", target, previously=self.session, log=("rerouted", "to hard"))
        [lease] = self.store.list_leases()
        successor = replace(target, dispatch="successor", terminal="successor-pane")
        self.assertTrue(self.store.restart_session(lease, successor, log=by_hand("restarted")))
        self.assertEqual([(row[2], row[6]) for row in logged(self.database)], [
            ("started", ""), ("rerouted", "by hand: to hard"),
        ])

    def test_a_requested_move_logs_moved_once_when_the_handoff_is_accepted(self):
        self.open()
        lease, = self.store.list_leases()
        for reason in ("5-hour 87%", "5-hour 88%"):
            self.store.request_move(lease, reason)
        with self.assertRaises(SessionMismatch):
            self.store.replace_session(7, "coder", replace(self.session, dispatch="two"),
                                       previously=replace(self.session, dispatch="stale"), log="handed_off")
        self.assertEqual([row[2] for row in logged(self.database)], ["started"])
        self.store.replace_session(7, "coder", replace(self.session, dispatch="two"), previously=self.session,
                                   log="handed_off")
        self.assertEqual([row[2:] for row in logged(self.database)][1:],
                         [("moved", "claude/opus/medium", "seat-one", "two", "5-hour 88%")])

    def test_a_forgotten_move_logs_a_plain_handoff(self):
        self.open()
        lease, = self.store.list_leases()
        self.store.request_move(lease, "5-hour 87%")
        self.store.forget_move("one")
        self.store.replace_session(7, "coder", replace(self.session, dispatch="two"), previously=self.session,
                                   log="handed_off")
        self.assertEqual([row[2] for row in logged(self.database)], ["started", "handed_off"])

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

    def test_a_known_worker_exit_is_logged_once_to_its_project_after_retirement(self):
        self.open(role="reviewer", log=None, session=replace(self.session, dispatch="gone"))
        self.assertTrue(self.store.delete_lease(7, "reviewer"))
        for dispatch, at in (("gone", 50), ("gone", 60), ("unslotted", 60)):
            confirm_exit(self.database, dispatch, at)
        self.assertEqual(logged(self.database),
                         [(7, "reviewer", "worker_exited", "claude/opus/medium", "seat-one", "gone", "")])


if __name__ == "__main__":
    unittest.main()
