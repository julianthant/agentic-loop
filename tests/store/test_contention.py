import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fleet import store
from fleet.store import DecisionsStore, LeaseExists, LeaseNotFound, LeaseSession, open_project
from fleet.store.accounts import AccountsStore
from fleet.store.events import ProjectEvents, watched
from fleet.store.runs import runner_state
from fleet.store.seats import prior_matches

REPO = "example/project"


class StoreContentionTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "project.db"

    def test_all_store_connections_share_wal_and_busy_budget(self):
        accounts = self.path.with_name("accounts.db")
        connect = store.sqlite3.connect
        opened = []

        class ObservedConnection(store.sqlite3.Connection):
            def close(self):
                try:
                    opened.append((self.execute("PRAGMA journal_mode").fetchone()[0],
                                   self.execute("PRAGMA busy_timeout").fetchone()[0]))
                finally:
                    super().close()

        def observe(*args, **kwargs):
            return connect(*args, **kwargs, factory=ObservedConnection)

        with patch.object(store.sqlite3, "connect", observe):
            with open_project(self.path) as project:
                project.list_leases()
            runner_state(self.path)
            watched(self.path)
            events = ProjectEvents(self.path, REPO)
            events.page()
            events.prune(0)
            store.read_seat_occupancy(None, 1, {}, 600, [self.path], set())
            prior_matches(self.path, {((str(self.path), 1, "coder"), "first")})
            AccountsStore(accounts).last_checked_at()
            AccountsStore(accounts).read_worker_environment("pane")
            DecisionsStore(accounts).list_decisions()

        self.assertEqual(opened, [("wal", 30000)] * 10)

    def test_many_simultaneous_first_opens_preserve_every_handoff(self):
        writers = 24
        start = Barrier(writers, timeout=30)

        def write(issue):
            session = LeaseSession(f"d{issue}", f"p{issue}", "host", "", "agent/model/medium", "normal")
            start.wait()
            with open_project(self.path) as project:
                project.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)
                project.update_lease(issue, "coder", dispatch=session.dispatch, terminal=session.terminal)
                project.complete_round(REPO, issue, dispatch=session.dispatch, terminal=session.terminal,
                                       branch=f"task/{issue}", worktree=f"work/{issue}", pushed=f"{issue:040x}")

        with ThreadPoolExecutor(writers) as pool:
            list(pool.map(write, range(1, writers + 1)))
        with open_project(self.path) as project:
            self.assertEqual(project.list_leases(), [])
            rounds = project.ticket_rounds(REPO)
            self.assertEqual({i: (r.dispatch, r.head_sha, r.state) for i, r in rounds.items()},
                             {i: (f"d{i}", f"{i:040x}", "ci_pending") for i in range(1, writers + 1)})
            self.assertEqual(set(project.parked_coders()), set(rounds))

    def test_competing_claims_and_different_heads_each_have_one_winner(self):
        def claim(index):
            session = LeaseSession(f"d{index}", f"p{index}", "host", "", "agent/model/medium", "normal")
            with open_project(self.path) as project:
                try:
                    project.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
                except LeaseExists:
                    return None
                return session

        def finish(head):
            with open_project(self.path) as project:
                try:
                    project.complete_round(REPO, 1, dispatch=owner.dispatch, terminal=owner.terminal,
                                           branch="task/one", worktree="work", pushed=head)
                except LeaseNotFound:
                    return None
                return head

        with ThreadPoolExecutor(8) as pool:
            owner, = filter(None, pool.map(claim, range(8)))
            winner, = filter(None, pool.map(finish, [f"{i:040x}" for i in range(8)]))
        with open_project(self.path) as project:
            self.assertEqual(project.list_leases(), [])
            self.assertEqual(project.parked_coder(1).session, owner)
            self.assertEqual(project.ticket_round(REPO, 1).head_sha, winner)
        self.assertEqual(len(ProjectEvents(self.path, REPO).page()), 1)

    def test_reopening_a_ready_project_reads_only_committed_leases_during_a_write(self):
        session = LeaseSession("first", "pane", "host", "", "agent/model/medium", "normal")
        with open_project(self.path) as writer, ThreadPoolExecutor(1) as pool:
            writer.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)

            def stage():
                with open_project(self.path) as reader:
                    lease, = reader.list_leases()
                    return lease.stage

            with writer.owned_lease(1, "coder", dispatch="first", terminal="pane"):
                writer.set_stage(1, "coder", "Releasing", None)
                self.assertEqual(pool.submit(stage).result(timeout=5), "Coding")
            self.assertEqual(stage(), "Releasing")

    def test_cold_seat_scan_needs_no_project_writer_and_sees_committed_owner(self):
        session = LeaseSession("first", "pane", "host", "seat", "agent/model/medium", "normal")
        with open_project(self.path, accounts={}) as writer, ThreadPoolExecutor(1) as pool:
            writer.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            with patch.object(store, "_initialized", {}), writer.owned_lease(
                1, "coder", dispatch="first", terminal="pane"
            ):
                writer.delete_lease(1, "coder")
                result = pool.submit(store.read_seat_occupancy, None, 1, {}, 600, [self.path], set())
                self.assertEqual(result.result(timeout=5), ([("agent", "seat", session.route)], set()))
            self.assertEqual(store.read_seat_occupancy(None, 1, {}, 600, [self.path], set()), ([], set()))

    def test_cold_seat_scan_initializes_missing_seat_tables_before_counting(self):
        session = LeaseSession("first", "pane", "host", "seat", "agent/model/medium", "normal")
        with open_project(self.path, accounts={}) as writer:
            writer.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            with writer._connection as connection:
                connection.execute("DROP TABLE lease_seat_origins")
        self.assertEqual(store.read_seat_occupancy(None, 1, {}, 600, [self.path], set()),
                         ([("agent", "seat", session.route)], set()))
