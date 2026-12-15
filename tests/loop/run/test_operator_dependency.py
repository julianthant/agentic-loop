import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

from fleet.cli import main
from fleet.cli.start import Controls
from fleet.loop.run.inputs import TrackingError
from fleet.store import DecisionsStore, LeaseSession, open_project, seats
from fleet.store.accounts import AccountKey, UsageReading
from fleet.store.landing import GATE_ROUND
from fleet.tracking.api import Project, Tracking

from .support import REPO, ROUTE, held_blocker
from .test_dependency_resume import link
from .test_rounds import RoundCase, SHA, run

HOLD = "Waiting on: operator to choose a window"
WAIT = "Waiting on: issue:2"


class OperatorDependencyTest(RoundCase):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.invoke("--blocked", HOLD)[0], 0)
        self.api = Tracking({REPO: Project(self.project.database)}, None, accounts_database=self.accounts.path)
        self.row = self.tracking.rows[0]
        self.row["blocked_by"] = [link(2)]
        self.row["card"]["step"] = {"text": HOLD}
        self.dependency = held_blocker(2)
        self.tracking.rows.append(self.dependency)
        with open_project(self.project.database) as store, store._connection as db:
            store.set_operator_digest(sha256(b"private").hexdigest())
            db.execute("UPDATE tickets SET ci_rounds = 2, fix_rounds = 1, resume_rounds = 1")

    def redirect(self, expected=HOLD, *, token="private", **env):
        self.row["round"] = self.api.rounds(REPO).get(1)
        controls = Controls(self.loop.machine, self.project, "mac", self.tracking, self.accounts)
        with (patch.dict(os.environ, {"FLEET_OPERATOR_TOKEN": token, **env}, clear=True),
              patch("fleet.cli.start.controls", return_value=controls),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(output)):
            code = main(["redirect-wait", "1", "--expected", expected, "--dependency", "2"])
        return code, output.getvalue()

    def refused(self, *args, **kwargs):
        before = self.ticket()
        code, output = self.redirect(*args, **kwargs)
        self.assertEqual(code, 1, output)
        self.assertEqual(self.ticket(), before)

    def test_requires_an_operator_and_the_exact_operator_hold(self):
        self.refused(token="wrong")
        self.refused(FLEET_ROLE="coder")
        self.refused(HOLD + " yesterday")
        with open_project(self.project.database) as store, store._connection as db:
            db.execute("UPDATE tickets SET blocked = 'Waiting on: CI'")
        self.refused("Waiting on: CI")

    def test_requires_fresh_open_link_and_unclaimed_ticket(self):
        for changes in ({"state": "closed"}, {"blocked_by_stale": True}, {"blocked_by": []},
                        {"blocked_by": [link(2, "other/project")]}, {"blocked_by": [link(2) | {"state": "CLOSED"}]},
                        {"labels": [{"name": "held"}]}, {"body": "Branch: task/other"},
                        {"waiting": {"questions": [{"id": "pending"}]}}, {"leases": [{"role": "reviewer"}]}):
            with self.subTest(changes=changes), patch.dict(self.row, changes):
                self.refused()
        with patch.dict(self.row["card"], agent={"text": "claim abc mac route tag"}):
            self.refused()
        with patch.dict(self.row["card"], step={"text": "Waiting on: operator for another reason"}):
            self.refused()
        with patch.dict(self.dependency, state="closed"):
            self.refused()
        with patch.object(self.tracking, "fresh_issue", side_effect=TrackingError("stale")):
            self.refused()

    def test_a_round_changed_while_tracking_is_read_is_preserved(self):
        lookup = self.tracking.fresh_issue

        def change(repo, number):
            if number == 2:
                with open_project(self.project.database) as store, store._connection as db:
                    db.execute("UPDATE tickets SET ci_rounds = 3")
            return lookup(repo, number)

        before = self.ticket()
        with patch.object(self.tracking, "fresh_issue", side_effect=change):
            self.assertEqual(self.redirect()[0], 1)
        self.assertEqual(self.ticket(), replace(before, ci_rounds=3))

    def test_last_admitted_coder_can_redirect_immediately_after_blocking(self):
        slot = (str(self.project.database.resolve()), 1, "coder")
        key = AccountKey("mac", "codex", "acct-mac")
        session = LeaseSession("admitted", "worker", key.host, key.account, ROUTE, "normal")
        reason = self.accounts.reservations(
            seats.admit, "last", key, ROUTE, UsageReading(self.clock.now, ()), now=self.clock.now, slot=slot,
            occupancy=lambda *_: ([], set()), decide=lambda *_: None)
        self.assertIsNone(reason)
        self.accounts.reservations(seats.note_dispatch, "last", session.dispatch,
                                   host=session.host, terminal=session.terminal)
        with open_project(self.project.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=session)
            store.complete_round(REPO, 1, dispatch=session.dispatch, terminal=session.terminal,
                                 branch="task/a", worktree=str(self.worktree), blocked=HOLD)
        self.assertEqual(self.leases(), [])
        self.assertIn(session.dispatch, self.accounts.reservations(seats.unresolved))
        code, output = self.redirect()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.ticket().blocked, WAIT)

    def test_a_start_reserved_before_a_lease_is_visible_refuses(self):
        slot = json.dumps([str(self.project.database.resolve()), 1, "coder"])
        self.accounts.reservations(lambda db: db.execute(
            "INSERT INTO seat_reservations (request, agent, account, route, slot, reserved_at, replacement) "
            "VALUES ('starting', 'codex', 'acct-mac', ?, ?, ?, 'replacement')", (ROUTE, slot, self.clock.now)))
        self.refused()
        self.accounts.reservations(seats.note_dispatch, "starting", "never-leased")
        self.refused()
        self.accounts.reservations(seats.note_dispatch, "starting", self.ticket().dispatch)
        self.assertTrue(self.accounts.reservations(seats.flag_replacement, "starting", "uncertain launch"))
        self.refused()

    def test_a_link_removed_during_verification_refuses(self):
        lookup = self.tracking.fresh_issue

        def unlink(repo, number):
            if number == 2:
                self.row["blocked_by"] = []
            return lookup(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=unlink):
            self.refused()

    def test_a_lease_taken_during_verification_wins(self):
        lookup = self.tracking.fresh_issue

        def racing(repo, number):
            if number == 2 and not self.leases():
                reviewer = LeaseSession("new", "other", "mac", "", ROUTE, "normal")
                with open_project(self.project.database) as store:
                    store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=reviewer, commit=SHA)
            return lookup(repo, number)

        with patch.object(self.tracking, "fresh_issue", side_effect=racing):
            self.refused()
        self.assertEqual(len(self.leases()), 1)

    def test_unfinished_release_and_unanswered_question_refuse(self):
        with open_project(self.project.database) as store, store._connection as db:
            db.execute("INSERT INTO questions VALUES ('q', 1, 'coder', 'old', NULL, NULL, 1)")
        self.refused()
        with open_project(self.project.database) as store:
            store.drop_question("q")
            store.begin_release(1, "release", "requeue", [], None)
        self.assertEqual(self.redirect()[0], 1)
        with open_project(self.project.database) as store:
            self.assertIsNone(store.ticket_round(REPO, 1))
            self.assertEqual(store.release_operation(1)["id"], "release")

    def exercise_resume(self):
        before = self.ticket()
        self.assertTrue(any(d["reason"] == HOLD for d in self.check()["decisions"]))
        for changed in (True, False):
            code, output = self.redirect()
            self.assertEqual(code, 0, output)
            self.assertEqual(json.loads(output), {"issue": 1, "blocked": WAIT, "changed": changed})
            after = self.ticket()
            self.assertEqual(after, replace(before, blocked=WAIT, updated_at=after.updated_at if changed else before.updated_at))
            before = after
        saved = self.api.rounds(REPO)[1]
        self.assertFalse(saved["needs_person"])
        self.assertEqual(saved["waits_on"], [{"repository": REPO, "number": 2}])
        self.assertFalse([d for d in self.check()["decisions"] if d["issue"] == 1])
        self.assertFalse([d for d in DecisionsStore(self.accounts.path).list_decisions() if HOLD in d.subject])
        self.assertEqual(self.row["card"]["stage"]["name"], "Waiting")
        self.assertEqual(self.row["card"]["step"]["text"], "Waiting for #2")
        self.assertEqual(self.starts(), [])
        self.dependency.update(state="closed")
        self.row["blocked_by"] = []
        for _ in range(3):
            self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1), self.logs)
        resumed = self.ticket()
        self.assertEqual(resumed, replace(before, blocked=None, resume_rounds=2, updated_at=resumed.updated_at))

    def test_ordinary_round_redirect_and_retry(self):
        self.exercise_resume()

    def test_gate_round_resumes_with_original_evidence_and_proof_required(self):
        self.row["body"] += "\nGate: copy proof"
        self.progress.write_text("Run the saved proof.")
        self.runs(run(conclusion="success"))
        with open_project(self.project.database) as store, store._connection as db:
            db.execute("UPDATE tickets SET source = 'gate', head_sha = ?, reviewed_sha = ?, landing_base = ?, "
                       "notes = ?, failure = ?", (SHA, "2" * 40, "3" * 40, GATE_ROUND + "run copy proof",
                                                   json.dumps({"gate": "copy proof", "run": [101, 1], "attempts": 1})))
        self.exercise_resume()
        self.assertIn("Prove the landing gate", self.starts()[0]["brief"])
        self.assertIn("run copy proof", self.starts()[0]["brief"])
