import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fleet.store import LeaseSession, StoreError, coder_sessions, open_project, record_session_base
from fleet.store.accounts import AccountsStore
from fleet.store.authors import history_gap
from fleet.store.database import connect
from fleet.store.review_history import Proof, recover_bases
from tests.cli.test_review_history import ReviewHistoryCase

REPO = "example/project"
FIRST = LeaseSession("ctx_first", "first-pane", "mac", "", "codex/sol/medium", "normal")
NEXT = LeaseSession("ctx_next", "next-pane", "mac", "", "claude/opus/medium", "normal")
LAST = LeaseSession("ctx_last", "last-pane", "mac", "", "codex/sol/medium", "normal")
A, B, HEAD = "a" * 40, "b" * 40, "c" * 40


class HistoryGapTest(unittest.TestCase):
    def test_names_the_session_that_blocks_review_by_position(self):
        sessions = [{"base": A}, {"base": B}, {"base": HEAD}]
        cases = (
            ([], {}, "no coder session is recorded"),
            ([{"base": A}, {"base": None}, {"base": None}], {}, "coder sessions 2, 3 of 3 have no recorded starting commit"),
            ([{"base": A}, {"base": None}], {}, "coder session 2 of 2 has no recorded starting commit"),
            (sessions, {A: False, B: None, HEAD: True}, "Git cannot compare the starting commit of coder session 2 of 3"),
            (sessions, {A: True, B: True, HEAD: True}, "coder session 1 of 3 already started from this commit"),
            (sessions, {A: False, B: True, HEAD: False},
             "coder session 3 of 3 started without a commit that an earlier session already had"),
            (sessions, {A: False, B: False, HEAD: True}, None),
        )
        for history, contains, expected in cases:
            with self.subTest(expected):
                self.assertEqual(history_gap(history, contains.get), expected)


class RecoverBasesTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = directory / "project.sqlite3"
        self.accounts = AccountsStore(directory / "accounts.sqlite3")
        with open_project(self.database) as store:
            store.open_lease(1, "coder", repository=REPO, stage="Coding", session=FIRST)
            store.replace_session(1, "coder", NEXT)
            store.replace_session(1, "coder", LAST)
            record_session_base(store, 1, FIRST.dispatch, A)

    def recover(self, prove, expected="proof"):
        with open_project(self.database) as store:
            return self.accounts.reservations(recover_bases, store, self.database, REPO, 1, HEAD, expected, prove)

    def bases(self):
        with open_project(self.database) as store:
            return [row["base"] for row in coder_sessions(store, 1)]

    def test_one_base_that_cannot_be_written_leaves_every_base_and_receipt_unwritten(self):
        proof = Proof("proof", {NEXT.dispatch: B, FIRST.dispatch: B}, {})
        with self.assertRaises(StoreError):
            self.recover(lambda history: proof)
        self.assertEqual(self.bases(), [A, None, None])

        self.assertTrue(self.recover(lambda history: Proof("proof", {NEXT.dispatch: B, LAST.dispatch: B}, {})))
        self.assertEqual(self.bases(), [A, B, B])

    def test_a_repeat_returns_the_receipt_without_proving_again(self):
        self.assertTrue(self.recover(lambda history: Proof("proof", {NEXT.dispatch: B, LAST.dispatch: B}, {})))
        self.assertFalse(self.recover(lambda history: self.fail("the receipt already settles this")))
        self.assertEqual(self.bases(), [A, B, B])

    def test_a_proof_that_differs_from_the_expected_one_writes_nothing(self):
        with self.assertRaisesRegex(StoreError, "changed since the inspection"):
            self.recover(lambda history: Proof("other", {NEXT.dispatch: B, LAST.dispatch: B}, {}))
        self.assertEqual(self.bases(), [A, None, None])


class RecoveryProvenanceTest(ReviewHistoryCase):
    BRANCH = "refs/heads/task/a"

    def retime(self, name, before, after):
        return self.rewrite(name, lambda lines: [line.replace(f"> {self.origin + before} ", f"> {self.origin + after} ")
                                                 for line in lines])

    def test_a_head_made_before_its_author_had_started_is_refused(self):
        proof = self.proof()
        for at in (505, 510):
            with self.subTest(at=at):
                restore = [self.retime(name, 600, at) for name in ("HEAD", self.BRANCH)]
                self.assert_refused("cannot be placed inside one session's run")
                self.assert_repair_refused(proof, "cannot be placed inside one session's run")
                for undo in restore:
                    undo()
        self.assertEqual(self.proof(), proof)

    def test_a_session_that_ended_before_it_started_is_refused(self):
        self.accounts_sql("UPDATE worker_exits SET exited_at = ? WHERE dispatch = 'ctx_three'", self.origin + 505.0)
        self.assert_refused("coder session 3 of 3 ended before it started")

    def test_worktree_and_branch_must_record_the_same_moves(self):
        proof = self.proof()
        for name, before, after in ((self.BRANCH, 600, 650), ("HEAD", 600, 650), (self.BRANCH, 200, 210)):
            with self.subTest(name=name, before=before):
                restore = self.retime(name, before, after)
                self.assert_refused("the worktree and branch histories disagree")
                self.assert_repair_refused(proof, "the worktree and branch histories disagree")
                restore()
        self.assertEqual(self.proof(), proof)

    def test_an_unresolved_replacement_terminal_is_refused(self):
        proof, reason = self.proof(), "a worker's terminal was replaced or is still being watched"
        watch = "INSERT INTO worker_exits VALUES (?, 7, ?, ?, 'mac', '', ?, ?)"
        for dispatch, role, terminal, exited in (
                ("ctx_two", "coder", "pane-replaced", None), ("ctx_two", "coder", "pane-replaced", self.origin + 490.0),
                ("ctx_two", "reviewer", "pane-replaced", self.origin + 650.0)):
            with self.subTest(dispatch=dispatch, exited=exited):
                self.project_sql(watch, dispatch, role, terminal, NEXT.route, exited)
                self.assert_refused(reason)
                self.assert_repair_refused(proof, reason)
                self.project_sql("DELETE FROM worker_exits")
        self.project_sql(watch, "ctx_two", "coder", "pane-two", NEXT.route, None)
        self.assertEqual(self.proof(), proof)
        self.accounts_sql("INSERT INTO worker_exits VALUES ('ctx_two', 'mac', 'pane-replaced', ?)", self.origin + 490.0)
        self.assert_refused(reason)

    def test_the_earliest_confirmed_exit_bounds_the_author(self):
        watch = "INSERT INTO worker_exits VALUES ('ctx_three', 7, 'coder', 'pane-three', 'mac', '', ?, ?)"
        event = ("INSERT INTO events (route, at, issue, role, kind, account, dispatch, text) "
                 "VALUES (?, ?, 7, 'coder', 'worker_exited', '', 'ctx_three', '')")
        proof = self.proof()
        for table, statement in (("worker_exits", watch), ("events", event)):
            for exited, reason in ((550, "the branch moved while no recorded session was running"),
                                   (600, "cannot be placed inside one session's run"),
                                   (505, "coder session 3 of 3 ended before it started"),
                                   (450, "a worker's exit contradicts its launch")):
                with self.subTest(table=table, exited=exited):
                    self.project_sql(statement, FIRST.route, float(self.origin + exited))
                    self.assert_refused(reason)
                    self.assert_repair_refused(proof, reason)
                    self.project_sql(f"DELETE FROM {table}")
            with self.subTest(table=table, exited="inside the run"):
                self.project_sql(statement, FIRST.route, float(self.origin + 650))
                self.assertNotEqual(self.proof(), proof)
                self.assert_repair_refused(proof, "changed since the inspection")
                self.project_sql(f"DELETE FROM {table}")
        self.accounts_sql("INSERT INTO exited_dispatches VALUES ('ctx_three', ?)", self.origin + 550.0)
        self.assert_refused("the branch moved while no recorded session was running")

    def test_a_recorded_worker_without_a_launch_is_refused(self):
        proof, reason = self.proof(), "a recorded worker has no launch record"
        watch = "INSERT INTO worker_exits VALUES ('ctx_unknown', 7, ?, 'pane-unknown', 'mac', '', ?, ?)"
        records = {
            "open watch": (watch, "reviewer", NEXT.route, None),
            "confirmed reviewer": (watch, "reviewer", NEXT.route, self.origin + 650.0),
            "confirmed coder": (watch, "coder", NEXT.route, self.origin + 650.0),
            "event": ("INSERT INTO events (at, issue, role, kind, route, account, dispatch, text) "
                      "VALUES (?, 7, 'coder', 'worker_exited', ?, '', 'ctx_unknown', '')", self.origin + 650.0, NEXT.route),
            "outcome": ("INSERT INTO outcome_sessions VALUES (7, 'ctx_unknown', ?, 'normal', ?)",
                        NEXT.route, self.origin + 590.0),
            "seat": ("INSERT INTO prior_lease_seats (issue, role, dispatch) VALUES (7, 'coder', ?)", "ctx_unknown"),
        }
        for name, (statement, *values) in records.items():
            with self.subTest(name):
                self.project_sql(statement, *values)
                self.assert_refused(reason)
                self.assert_repair_refused(proof, reason)
                for table in ("worker_exits", "events", "outcome_sessions", "prior_lease_seats"):
                    self.project_sql(f"DELETE FROM {table} WHERE dispatch = 'ctx_unknown'")
        self.project_sql(watch, "reviewer", NEXT.route, self.origin + 650.0)
        self.accounts_sql("INSERT INTO worker_exits VALUES ('ctx_unknown', 'mac', 'pane-unknown', ?)", self.origin + 650.0)
        self.assert_refused(reason)
        self.session("unknown", NEXT.route, 590, None, exited=None, listed=False, role="reviewer", worktree="/elsewhere")
        self.assertEqual(self.proof(), proof)

    def test_both_records_of_a_session_start_must_agree(self):
        proof = self.proof()
        reason = "coder session {} of 3 has conflicting start records"
        changes = (
            (3, "UPDATE outcome_sessions SET started_at = ? WHERE dispatch = 'ctx_three'", self.origin + 650.0),
            (2, "UPDATE outcome_sessions SET started_at = ? WHERE dispatch = 'ctx_two'", self.origin + 310.0),
            (1, "UPDATE outcome_sessions SET route = ? WHERE dispatch = 'ctx_one'", NEXT.route),
            (3, "DELETE FROM outcome_sessions WHERE dispatch = ?", "ctx_three"),
        )
        for number, statement, value in changes:
            with self.subTest(statement):
                with open_project(self.database) as store:
                    saved = [tuple(row) for row in store._connection.execute("SELECT * FROM outcome_sessions")]
                self.project_sql(statement, value)
                self.assert_refused(reason.format(number))
                self.assert_repair_refused(proof, reason.format(number))
                self.project_sql("DELETE FROM outcome_sessions")
                for row in saved:
                    self.project_sql("INSERT INTO outcome_sessions VALUES (?, ?, ?, ?, ?)", *row)
        self.assertEqual(self.proof(), proof)

    def test_moves_during_the_first_launch_must_match_in_both_histories(self):
        proof, reason = self.proof(), "the worktree and branch histories disagree"
        restore = [self.retime("HEAD", 200, 105), self.retime(self.BRANCH, 200, 106)]
        self.assert_refused(reason)
        self.assert_repair_refused(proof, reason)
        for undo in restore:
            undo()
        self.assertEqual(self.proof(), proof)

    def test_a_fresh_process_cannot_restore_a_lost_start_before_judging_it(self):
        def saved(statement):
            with closing(connect(self.database, read_only=True)) as connection:
                return connection.execute(statement).fetchall()

        lost = "SELECT * FROM outcome_sessions WHERE dispatch = 'ctx_three'"
        proof = self.proof()
        self.project_sql("DELETE FROM outcome_sessions WHERE dispatch = 'ctx_three'")

        with patch.dict("fleet.store._initialized", clear=True):
            code, _, error = self.repair(proof)

        self.assertEqual(code, 1)
        self.assertIn("coder session 3 of 3 has conflicting start records", error)
        self.assertEqual(saved(lost), [])
        self.assertEqual(saved("SELECT * FROM base_recoveries"), [])
        self.assertEqual(saved("SELECT base FROM coder_sessions ORDER BY rowid"), [(self.base,), (None,), (self.second,)])

        with patch.dict("fleet.store._initialized", clear=True), open_project(self.database):
            pass
        self.assertEqual(len(saved(lost)), 1)

    def test_repair_works_in_a_fresh_process(self):
        proof = self.proof()
        with patch.dict("fleet.store._initialized", clear=True):
            code, _, error = self.repair(proof)
        self.assertEqual(code, 0, error)
        self.assertEqual(self.bases(), [self.base, self.first, self.second])


if __name__ == "__main__":
    unittest.main()
