import tempfile
import unittest
from pathlib import Path

from fleet.store import LeaseSession, forget_coder_sessions, open_project
from fleet.store.outcomes import closed_outcomes, due_closes, record_closes

REPO = "team/project"
SOL = "codex/gpt-sol/medium"
OPUS = "claude/opus/medium"
FIRST = LeaseSession("one", "pane-one", "mac", "seat-one", SOL, "normal")
SECOND = LeaseSession("two", "pane-two", "mac", "seat-two", OPUS, "hard")
ROUND = ("INSERT OR REPLACE INTO tickets (repository, issue, state, branch, worktree, ci_rounds, tier, updated_at, host, "
         "dispatch, terminal) VALUES (?, ?, 'ci_pending', 'task/a', '/work', ?, 'normal', 1, 'mac', 'one', 'pane-one')")


class OutcomesCase(unittest.TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(tempfile.TemporaryDirectory())) / "project.sqlite3"
        self.store = self.enterContext(open_project(self.database))

    def start(self, issue=7, session=FIRST, role="coder"):
        self.store.open_lease(issue, role, repository=REPO, stage="Coding", session=session)

    def execute(self, statement, values=()):
        with self.store._connection as connection:
            return connection.execute(statement, values).fetchall()

    def sessions(self, issue=7):
        return [tuple(row) for row in self.execute(
            "SELECT dispatch, route, tier FROM outcome_sessions WHERE issue = ? ORDER BY rowid", (issue,))]

    def red_ci(self, issue=7):
        self.execute("UPDATE tickets SET state = 'ci_pending' WHERE issue = ?", (issue,))
        self.assertTrue(self.store.settle_round_ci(self.store.ticket_round(REPO, issue), "ci_failed"))

    def outcome(self, issue=7):
        return next((found for found in closed_outcomes(self.store, REPO, 0) if found["issue"] == issue), None)


class SessionLogTest(OutcomesCase):
    def test_every_coder_session_is_logged_with_its_route_and_tier_and_outlives_its_lease(self):
        self.start()
        self.store.replace_session(7, "coder", SECOND, log="restarted")
        self.start(session=LeaseSession("review", "pane-review", "mac", "seat-one", SOL, "normal"), role="reviewer")
        self.store.delete_lease(7, "reviewer")
        self.store.delete_lease(7, "coder")
        forget_coder_sessions(self.store, [7])

        self.assertEqual(self.sessions(), [("one", SOL, "normal"), ("two", OPUS, "hard")])

    def test_a_store_from_before_the_log_gains_it_with_the_sessions_and_red_rounds_still_on_record(self):
        self.start()
        self.execute(ROUND, (REPO, 7, 2))
        for name in ("log_first_outcome_session", "log_next_outcome_session", "count_red_ci_rounds"):
            self.execute(f"DROP TRIGGER {name}")
        for name in ("outcome_sessions", "ticket_outcomes"):
            self.execute(f"DROP TABLE {name}")

        with open_project(self.database) as reopened:
            record_closes(reopened, REPO, [(7, "backend", "tdd", True)])
            [found] = closed_outcomes(reopened, REPO, 0)

        self.assertEqual((found["sessions"], found["route"], found["tier"], found["ci_rounds"]), (1, SOL, "normal", 2))


class RedRoundTest(OutcomesCase):
    def test_red_ci_rounds_add_up_across_a_count_reset_and_a_rewritten_round(self):
        self.start()
        self.store.delete_lease(7, "coder")
        self.execute(ROUND, (REPO, 7, 0))
        self.red_ci()
        self.store.reset_round_ci_count(self.store.ticket_round(REPO, 7), notes="ruling")
        self.red_ci()
        self.execute(ROUND, (REPO, 7, 1))
        self.store.forget_ticket_round(REPO, 7)
        record_closes(self.store, REPO, [(7, "backend", "tdd", False)])

        self.assertEqual(self.outcome()["ci_rounds"], 2)

    def test_a_green_round_counts_nothing(self):
        self.start()
        self.store.delete_lease(7, "coder")
        self.execute(ROUND, (REPO, 7, 0))
        self.assertTrue(self.store.settle_round_ci(self.store.ticket_round(REPO, 7), "ci_green"))
        record_closes(self.store, REPO, [(7, "backend", "tdd", False)])

        self.assertEqual(self.outcome()["ci_rounds"], 0)


class CloseTest(OutcomesCase):
    def test_a_close_is_due_once_and_again_only_for_a_later_merge_or_a_later_session(self):
        self.start()
        self.assertEqual(due_closes(self.store, REPO, {7: False, 8: True}), [7])
        record_closes(self.store, REPO, [(7, "backend", "none", False)])
        first = self.outcome()

        self.assertEqual(due_closes(self.store, REPO, {7: False}), [])
        self.assertEqual(due_closes(self.store, REPO, {7: True}), [7])
        record_closes(self.store, REPO, [(7, "backend", "none", True)])
        merged = self.outcome()
        self.assertEqual((first["merged"], merged["merged"], merged["closed_at"]), (False, True, first["closed_at"]))

        self.execute("UPDATE ticket_outcomes SET closed_at = closed_at - 100")
        self.store.replace_session(7, "coder", SECOND, log="restarted")
        self.assertIsNone(self.outcome())
        self.assertEqual(due_closes(self.store, REPO, {7: True}), [7])
        record_closes(self.store, REPO, [(7, "backend", "none", True)])
        self.assertGreater(self.outcome()["closed_at"], first["closed_at"] - 100)

    def test_a_closed_outcome_carries_the_whole_record(self):
        self.start()
        self.store.replace_session(7, "coder", SECOND, log="restarted")
        self.store.replace_session(7, "coder", LeaseSession("three", "pane-3", "mac", "seat-one", SOL, "hard"),
                                   log="restarted")
        for sha, verdict in (("a" * 40, "FIX"), ("b" * 40, "FIX"), ("c" * 40, "PUSH")):
            self.execute("INSERT INTO verdicts (repository, issue, sha, verdict, findings, recorded_at, tier, source) "
                         "VALUES (?, 7, ?, ?, 'findings', 1, 'hard', 'review')", (REPO, sha, verdict))
        record_closes(self.store, REPO, [(7, "ui", "none", True)])
        found = self.outcome()

        self.assertEqual({name: found[name] for name in (
            "issue", "tier", "kind", "skills", "routes", "route", "sessions", "ci_rounds", "fix_verdicts", "reviews",
            "merged")}, {
            "issue": 7, "tier": "hard", "kind": "ui", "skills": "none", "routes": [SOL, OPUS], "route": SOL,
            "sessions": 3, "ci_rounds": 0, "fix_verdicts": 2, "reviews": 3, "merged": True})
        self.assertLessEqual(found["started_at"], found["closed_at"])

    def test_only_closed_outcomes_of_the_repository_inside_the_window_are_served(self):
        for issue, session in ((7, FIRST), (8, SECOND)):
            self.start(issue, session)
        self.execute(ROUND, (REPO, 8, 0))
        self.store.delete_lease(8, "coder")
        self.red_ci(8)
        record_closes(self.store, REPO, [(7, "backend", None, False)])
        record_closes(self.store, "team/other", [(7, "backend", None, False)])
        closed_at = self.outcome()["closed_at"]

        self.assertEqual([found["issue"] for found in closed_outcomes(self.store, REPO, 0)], [7])
        self.assertEqual(closed_outcomes(self.store, REPO, closed_at + 1), [])
        self.assertIsNone(self.outcome()["skills"])


if __name__ == "__main__":
    unittest.main()
