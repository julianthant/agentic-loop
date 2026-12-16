import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock, patch

from fleet.cli import main
from fleet.cli.start import Controls
from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError
from fleet.store import DecisionsStore, LeaseSession, open_project, seats
from fleet.store.accounts import AccountKey, UsageReading
from fleet.store.landing import GATE_ROUND
from fleet.tracking.api import Project, Tracking
from fleet.tracking.poller import IssueFlights

from .support import REPO, ROUTE, Clock, held_blocker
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
        self.pause = Mock()
        with open_project(self.project.database) as store, store._connection as db:
            store.set_operator_digest(sha256(b"private").hexdigest())
            db.execute("UPDATE tickets SET ci_rounds = 2, fix_rounds = 1, resume_rounds = 1")

    def redirect(self, expected=HOLD, *, token="private", completed=False, **env):
        self.row["round"] = self.api.rounds(REPO).get(1)
        controls = Controls(self.loop.machine, self.project, "mac", self.tracking, self.accounts)
        with (patch.dict(os.environ, {"FLEET_OPERATOR_TOKEN": token, **env}, clear=True),
              patch("fleet.cli.start.controls", return_value=controls),
              patch("fleet.cli.redirect_wait.sleep", self.pause, create=True),
              redirect_stdout(io.StringIO()) as output, redirect_stderr(output)):
            code = main(["redirect-wait", "1", "--expected", expected, "--dependency", "2",
                         *(["--completed"] if completed else [])])
        return code, output.getvalue()

    def refused(self, *args, **kwargs):
        before = self.ticket()
        code, output = self.redirect(*args, **kwargs)
        self.assertEqual(code, 1, output)
        self.assertEqual(self.ticket(), before)

    def complete(self):
        self.dependency.update(state="closed", state_reason="completed", closed_at="2026-01-01T00:00:00Z")
        self.row["blocked_by"] = [link(2) | {"state": "CLOSED"}]

    def save_gate(self):
        self.row["body"] += "\nGate: copy proof"
        with open_project(self.project.database) as store, store._connection as db:
            db.execute("UPDATE tickets SET source = 'gate', head_sha = ?, reviewed_sha = ?, landing_base = ?, "
                       "notes = ?, failure = ?", (SHA, "2" * 40, "3" * 40, GATE_ROUND + "run copy proof",
                                                   json.dumps({"gate": "copy proof", "run": [101, 1], "attempts": 1})))

    def on_read(self, position, change):
        lookup, reads = self.tracking.fresh_issue, []

        def changing(repo, number):
            reads.append(number)
            if len(reads) == position:
                change()
            return lookup(repo, number)

        return patch.object(self.tracking, "fresh_issue", side_effect=changing)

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

    def test_a_completed_dependency_needs_the_explicit_option_and_the_same_authority(self):
        self.complete()
        self.refused()
        self.refused(token="wrong", completed=True)
        self.refused(FLEET_ROLE="coder", completed=True)
        self.refused(HOLD + " yesterday", completed=True)
        code, output = self.redirect(completed=True)
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output), {"issue": 1, "blocked": WAIT, "changed": True})

    def test_the_completed_option_refuses_an_open_dependency(self):
        self.refused(completed=True)

    def test_the_completed_option_refuses_missing_mismatched_or_ambiguous_evidence(self):
        self.complete()
        self.save_gate()
        closed = link(2) | {"state": "CLOSED"}
        for changes in ({"blocked_by": []}, {"blocked_by": None}, {"blocked_by_stale": True}, {"blocked_by": [link(2)]},
                        {"blocked_by": [closed, link(2)]}, {"blocked_by": [closed, closed]},
                        {"blocked_by": [link(2, "other/project") | {"state": "CLOSED"}]},
                        {"blocked_by": [{"number": 2, "state": "CLOSED"}]},
                        {"blocked_by": [closed, {"number": 2, "state": "CLOSED"}]},
                        {"body": self.row["body"].replace("task/a", "task/b")},
                        {"body": self.row["body"].replace("copy proof", "other proof")},
                        {"pull_request": {"head": {"sha": "9" * 40}}}, {"labels": [{"name": "held"}]},
                        {"leases": [{"role": "reviewer"}]}, {"waiting": {"questions": [{"id": "pending"}]}}):
            with self.subTest(changes=changes), patch.dict(self.row, changes):
                self.refused(completed=True)
        for changes in ({"state": "open", "state_reason": "reopened"}, {"state_reason": "not_planned"},
                        {"state_reason": "duplicate"}, {"state_reason": None}, {"closed_at": None}, {"closed_at": ""},
                        {"closed_at": "yesterday"}, {"closed_at": "2026-13-01T00:00:00Z"}, {"closed_at": 5}):
            with self.subTest(changes=changes), patch.dict(self.dependency, changes):
                self.refused(completed=True)
        with patch.dict(self.dependency):
            del self.dependency["closed_at"]
            self.refused(completed=True)
        for changes in ({"return_value": "9" * 40}, {"return_value": None}, {"side_effect": GitHubError("unavailable")}):
            with self.subTest(changes=changes), patch("fleet.github.client.GitHub.branch_head", **changes):
                self.refused(completed=True)
        with patch.object(self.tracking, "fresh_issue", side_effect=TrackingError("stale")):
            self.refused(completed=True)

    def test_the_completed_option_refuses_evidence_that_changes_before_the_second_read(self):
        self.complete()
        self.save_gate()
        card = self.row["card"]
        for name, change in {
            "unlinked": lambda: self.row.update(blocked_by=[]),
            "relinked as open": lambda: self.row.update(blocked_by=[link(2)]),
            "branch": lambda: self.row.update(body=self.row["body"].replace("task/a", "task/b")),
            "gate": lambda: self.row.update(body=self.row["body"].replace("copy proof", "other proof")),
            "new blocker": lambda: self.row.update(blocked_by=[*self.row["blocked_by"], link(3)]),
            "claim": lambda: self.row.update(card=card | {"agent": {"text": "claim abc mac route tag"}}),
            "lease": lambda: self.row.update(leases=[{"role": "coder"}]),
            "reopened": lambda: self.dependency.update(state="open", state_reason="reopened"),
            "closed again": lambda: self.dependency.update(closed_at="2026-01-02T00:00:00Z"),
            "head": lambda: setattr(self.remote_head, "return_value", "9" * 40),
        }.items():
            with self.subTest(name), patch.dict(self.row), patch.dict(self.dependency), self.on_read(3, change):
                self.refused(completed=True)
            self.remote_head.return_value = SHA

    def test_completed_reads_do_not_compare_one_shared_observation(self):
        self.complete()
        upstream, card = self.tracking.fresh_issue, self.row["card"]
        for name, change in {
            "unlinked": lambda: self.row.update(blocked_by=[]),
            "claim": lambda: self.row.update(card=card | {"agent": {"text": "claim abc mac route tag"}}),
            "closed again": lambda: self.dependency.update(closed_at="2026-01-02T00:00:00Z"),
            "unchanged": lambda: None,
        }.items():
            clock = Clock(1000)
            flights = IssueFlights(clock)
            self.pause.side_effect = lambda seconds: setattr(clock, "now", clock.now + seconds)

            def recent(repo, number):
                return flights.read((repo, number), lambda: deepcopy(upstream(repo, number)),
                                    fresh=False, bounded=True)["data"]

            self.row["round"] = self.api.rounds(REPO).get(1)
            polled = {number: deepcopy(recent(REPO, number)) for number in (1, 2)}
            with (self.subTest(name), patch.dict(self.row), patch.dict(self.dependency),
                  patch.object(self.tracking, "fresh_issue", side_effect=lambda repo, number: polled[number]),
                  patch.object(self.tracking, "start_issue", side_effect=recent)):
                change()
                if name == "unchanged":
                    self.assertEqual(self.redirect(completed=True)[0], 0)
                else:
                    self.refused(completed=True)

    def test_a_change_after_the_last_completed_read_is_not_overwritten(self):
        self.complete()

        def count():
            with open_project(self.project.database) as store, store._connection as db:
                db.execute("UPDATE tickets SET ci_rounds = 3")

        def lease():
            reviewer = LeaseSession("new", "other", "mac", "", ROUTE, "normal")
            with open_project(self.project.database) as store:
                store.open_lease(1, "reviewer", repository=REPO, stage="Reviewing", session=reviewer, commit=SHA)

        before = self.ticket()
        with self.on_read(4, count):
            self.assertEqual(self.redirect(completed=True)[0], 1)
        self.assertEqual(self.ticket(), replace(before, ci_rounds=3))
        with self.on_read(4, lease):
            self.refused(completed=True)
        self.assertEqual(len(self.leases()), 1)

    def test_a_pending_start_refuses_a_completed_dependency(self):
        self.complete()
        slot = json.dumps([str(self.project.database.resolve()), 1, "coder"])
        self.accounts.reservations(lambda db: db.execute(
            "INSERT INTO seat_reservations (request, agent, account, route, slot, reserved_at, replacement) "
            "VALUES ('starting', 'codex', 'acct-mac', ?, ?, ?, 'replacement')", (ROUTE, slot, self.clock.now)))
        self.refused(completed=True)

    def test_another_open_blocker_or_a_reopened_dependency_still_prevents_the_start(self):
        self.complete()
        other = held_blocker(3)
        self.tracking.rows.append(other)
        self.row["blocked_by"].append(link(3))
        code, output = self.redirect(completed=True)
        self.assertEqual(code, 0, output)
        for _ in range(3):
            self.check()
        self.assertEqual((self.starts(), self.leases(), self.ticket().blocked), ([], [], WAIT))
        other.update(state="closed")
        self.dependency.update(state="open", state_reason="reopened")
        self.row["blocked_by"] = [link(2)]
        for _ in range(3):
            self.check()
        self.assertEqual((self.starts(), self.leases(), self.ticket().blocked), ([], [], WAIT))
        self.complete()
        for _ in range(3):
            self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1), self.logs)

    def exercise_completed(self):
        self.complete()
        before = self.ticket()
        self.assertTrue(any(d["reason"] == HOLD for d in self.check()["decisions"]))
        self.assertEqual(self.starts(), [])
        for changed in (True, False):
            code, output = self.redirect(completed=True)
            self.assertEqual(code, 0, output)
            self.assertEqual(json.loads(output), {"issue": 1, "blocked": WAIT, "changed": changed})
            after = self.ticket()
            self.assertEqual(after, replace(before, blocked=WAIT, updated_at=after.updated_at if changed else before.updated_at))
            before = after
        for _ in range(3):
            self.check()
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1), self.logs)
        resumed = self.ticket()
        self.assertEqual(resumed, replace(before, blocked=None, resume_rounds=2, updated_at=resumed.updated_at))
        self.refused(completed=True)
        self.assertEqual((len(self.starts()), len(self.leases())), (1, 1))

    def test_an_ordinary_round_resumes_once_after_its_dependency_completed(self):
        self.exercise_completed()

    def test_a_gate_round_resumes_once_after_its_dependency_completed_and_still_needs_proof(self):
        self.progress.write_text("Run the saved proof.")
        self.runs(run(conclusion="success"))
        self.save_gate()
        self.exercise_completed()
        self.assertIn("Prove the landing gate", self.starts()[0]["brief"])
        self.assertIn("run copy proof", self.starts()[0]["brief"])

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
        self.pause.assert_not_called()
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
        self.progress.write_text("Run the saved proof.")
        self.runs(run(conclusion="success"))
        self.save_gate()
        self.exercise_resume()
        self.assertIn("Prove the landing gate", self.starts()[0]["brief"])
        self.assertIn("run copy proof", self.starts()[0]["brief"])
