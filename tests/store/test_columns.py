import json
import tempfile
import unittest
from dataclasses import fields, make_dataclass, replace
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.request import urlopen

from fleet.store import LeaseSession, open_project
from fleet.store.decisions import Decision, DecisionsStore
from fleet.store.events import ProjectEvents
from fleet.store.tickets import TicketRound
from fleet.tracking.api import Project, Tracking, make_server
from tests.tracking.api.test_api import FakePoller

REPO = "team/project"
SHA = "a" * 40
CODER = LeaseSession("ctx_coder", "coder-pane", "mac", "", "codex/sol/medium", "normal")


def hand_back(store, issue):
    store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=CODER)
    store.complete_round(REPO, issue, dispatch=CODER.dispatch, terminal=CODER.terminal,
                         branch="task/example", worktree="/checkouts/task", pushed=SHA)


class ProjectRowsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.directory / "project.sqlite3"

    def test_store_readers_ignore_a_column_added_by_newer_code(self):
        with open_project(self.database) as store:
            hand_back(store, 1)
            coder = replace(CODER, dispatch="ctx_two", terminal="pane-two")
            reviewer = replace(CODER, dispatch="ctx_review", terminal="pane-review")
            store.open_lease(2, "coder", repository=REPO, stage="Coding", session=coder)
            store.open_lease(2, "reviewer", repository=REPO, stage="Reviewing", session=reviewer,
                             spawned_by={"dispatch": coder.dispatch, "terminal": coder.terminal})
            with store._connection as connection:
                connection.execute(
                    "INSERT INTO review_attempts (issue, sha, request, owner, phase) VALUES (2, ?, 'r1', 'loop', 'starting')",
                    (SHA,))
                connection.execute(
                    "INSERT INTO verdicts (repository, issue, sha, verdict, findings, recorded_at, tier, source,"
                    " reviewer, terminal) VALUES (?, 1, ?, 'FIX', 'Review findings', 100, 'normal', 'review', ?, ?)",
                    (REPO, SHA, reviewer.dispatch, reviewer.terminal))
                for table in ("tickets", "leases", "spawned", "owned", "review_attempts", "verdicts", "parked_coders"):
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN added_by_newer_code TEXT DEFAULT 'new'")

                for column in ("session", "age_seconds", "spawned", "coder_routes", "exited_at"):
                    connection.execute(f"ALTER TABLE leases ADD COLUMN {column} TEXT DEFAULT 'collision'")

        with open_project(self.database) as store:
            self.assertEqual(store.ticket_round(REPO, 1).head_sha, SHA)
            self.assertEqual(list(store.ticket_rounds(REPO)), [1])
            coder_lease, reviewer_lease = store.list_leases()
            self.assertEqual(coder_lease.session, coder)
            self.assertEqual(reviewer_lease.session, reviewer)
            self.assertEqual(coder_lease.coder_routes, [coder.route, coder.route])
            self.assertFalse(coder_lease.exited)
            self.assertGreaterEqual(coder_lease.age_seconds, 0)
            self.assertEqual(coder_lease.spawned, [
                {"dispatch": reviewer.dispatch, "terminal": reviewer.terminal, "host": reviewer.host, "done": False},
            ])
            self.assertTrue(store.owned(1))
            self.assertEqual(store.parked_coder(1).session, CODER)
            self.assertEqual(store.parked_coders(), {1: store.parked_coder(1)})
            self.assertEqual(store.review_attempt(2).request, "r1")
            verdict = store.canonical_verdict(REPO, 1, SHA)
            self.assertEqual(verdict.findings, "Review findings")
            self.assertEqual(store.reviewed_verdict(REPO, 1, reviewer.dispatch, reviewer.terminal), verdict)

            self.assertTrue(store.delete_lease(2, "reviewer", session=reviewer, log=("ended", "test removal")))
            self.assertEqual([row.role for row in store.list_leases()], ["coder"])
            event = ProjectEvents(self.database, REPO).page(0)[-1]
            self.assertEqual((event["dispatch"], event["kind"], event["text"]), (reviewer.dispatch, "ended", "test removal"))

    def test_decisions_ignore_a_column_added_by_newer_code(self):
        store = DecisionsStore(self.directory / "decisions.sqlite3")
        decision = Decision("m1", "question", "ctx_1", "Subject", "Body", 100)
        store.add(decision)
        with store._connect() as connection:
            connection.execute("ALTER TABLE decisions ADD COLUMN added_by_newer_code TEXT DEFAULT 'new'")
        self.assertEqual(store.list_decisions(), [decision])

    def test_issue_read_replays_both_night_cases_with_an_older_ticket_reader(self):
        with open_project(self.database) as store:
            hand_back(store, 7)
            with store._connection as connection:
                connection.execute("ALTER TABLE tickets ADD COLUMN added_by_newer_code TEXT DEFAULT 'new'")
                connection.execute("UPDATE tickets SET failure = 'transient', resume_rounds = 1 WHERE issue = 7")
        tracking = Tracking({REPO: Project(self.database)}, FakePoller())
        server = make_server(("127.0.0.1", 0), tracking)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/api/issues?repo={REPO}&number=7"

        for newer in ("failure", "resume_rounds"):
            with self.subTest(column=newer):
                older = make_dataclass("OlderTicketRound", [(field.name, field.type) for field in fields(TicketRound)
                                                           if field.name != newer])
                with patch("fleet.store.tickets.TicketRound", older), urlopen(url, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)["data"]["round"]["state"], "ci_pending")
