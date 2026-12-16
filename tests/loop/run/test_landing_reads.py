import tempfile
import unittest
from pathlib import Path
from threading import Barrier, Lock, Thread
from time import sleep
from types import SimpleNamespace

from fleet.loop.run import landing
from fleet.loop.run.inputs import TrackingError
from fleet.store import LeaseSession, open_project

from .support import MACHINE, REPO, ROUTE

ISSUES = (1, 2, 3, 4)
READ_SECONDS = 0.2
TIMEOUT_SECONDS = 0.3


class QueueingTracking:
    def __init__(self):
        self.queue = Lock()
        self.read = []
        self.timed_out = []

    def fresh_issue(self, repo, number):
        if not self.queue.acquire(timeout=TIMEOUT_SECONDS):
            self.timed_out.append(number)
            raise TrackingError("tracking GET issues: timed out")
        try:
            sleep(READ_SECONDS)
            self.read.append(number)
            return {"number": number, "state": "closed"}
        finally:
            self.queue.release()


class ConcurrentLandingReadTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "fleet.sqlite3"
        with open_project(self.database, accounts={}) as store:
            for issue in ISSUES:
                session = LeaseSession(f"dispatch_{issue}", f"term_{issue}", "mac", "", ROUTE, "normal")
                store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)
                store.complete_round(REPO, issue, dispatch=session.dispatch, terminal=session.terminal,
                                     branch=f"task/{issue}", worktree=directory.name, pushed="a" * 40)
                store.settle_landing(store.ticket_round(REPO, issue), "push")
            self.states = list(store.ticket_rounds(REPO).values())

    def test_concurrent_advances_do_not_time_out_each_others_reads(self):
        tracking = QueueingTracking()
        loop = SimpleNamespace(tracking=tracking, machine={"tiers": MACHINE["tiers"]})
        project = SimpleNamespace(database=self.database)
        start = Barrier(len(self.states))
        errors = []

        def advance(state):
            start.wait()
            try:
                landing.advance(loop, project, state)
            except Exception as error:
                errors.append(error)

        threads = [Thread(target=advance, args=(state,)) for state in self.states]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)

        self.assertEqual((errors, tracking.timed_out, sorted(tracking.read)), ([], [], list(ISSUES)))
