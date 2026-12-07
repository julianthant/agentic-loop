from dataclasses import dataclass

from .authors import record_session_base, write_head_author
from .errors import StoreError
from .lease_rows import LeaseNotFound, SessionMismatch

TICKETS_SCHEMA = """CREATE TABLE IF NOT EXISTS tickets (
    repository TEXT NOT NULL,
    issue INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('coding', 'ci_pending', 'ci_failed', 'ci_green', 'reviewing', 'fix', 'push')),
    head_sha TEXT,
    branch TEXT NOT NULL,
    worktree TEXT NOT NULL,
    ci_rounds INTEGER NOT NULL,
    tier TEXT NOT NULL,
    updated_at REAL NOT NULL,
    host TEXT NOT NULL,
    dispatch TEXT NOT NULL,
    terminal TEXT NOT NULL,
    blocked TEXT,
    notes TEXT,
    fix_rounds INTEGER NOT NULL DEFAULT 0,
    coder_route TEXT,
    PRIMARY KEY (repository, issue)
)"""
VERDICTS_SCHEMA = """CREATE TABLE IF NOT EXISTS verdicts (
    repository TEXT NOT NULL,
    issue INTEGER NOT NULL,
    sha TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('PUSH', 'FIX')),
    findings TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (repository, issue, sha)
)"""


def migrate_tickets(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(tickets)")}
    if columns and "fix_rounds" not in columns:
        connection.execute("ALTER TABLE tickets RENAME TO tickets_v1")
        connection.execute(TICKETS_SCHEMA)
        connection.execute("INSERT INTO tickets SELECT *, 0, NULL FROM tickets_v1")
        connection.execute("DROP TABLE tickets_v1")
    connection.execute(TICKETS_SCHEMA)
    connection.execute(VERDICTS_SCHEMA)


@dataclass(frozen=True)
class TicketRound:
    repository: str
    issue: int
    state: str
    head_sha: str | None
    branch: str
    worktree: str
    ci_rounds: int
    tier: str
    updated_at: float
    host: str
    dispatch: str
    terminal: str
    blocked: str | None
    notes: str | None
    fix_rounds: int = 0
    coder_route: str | None = None

    @property
    def key(self):
        return self.repository, self.issue


class RoundConflict(StoreError):
    pass


class TicketRounds:
    def ticket_round(self, repo, issue):
        row = self._connection.execute("SELECT * FROM tickets WHERE repository = ? AND issue = ?",
                                       (repo, issue)).fetchone()
        return TicketRound(**row) if row else None

    def ticket_rounds(self, repo):
        return {row["issue"]: TicketRound(**row) for row in self._connection.execute(
            "SELECT * FROM tickets WHERE repository = ?", (repo,))}

    def complete_round(self, repo, issue, *, dispatch, terminal, branch, worktree, pushed=None, blocked=None):
        with self._transaction(immediate=True):
            previous = self.ticket_round(repo, issue)
            if (previous and (previous.dispatch, previous.terminal, previous.branch, previous.worktree,
                              previous.blocked) == (dispatch, terminal, branch, worktree, blocked)
                    and (blocked is not None or previous.head_sha == pushed)):
                return
            owner = self._connection.execute(
                "SELECT * FROM leases WHERE repository = ? AND issue = ? AND role = 'coder'", (repo, issue)
            ).fetchone()
            if owner is None:
                raise LeaseNotFound(f"No coder lease for issue {issue}.")
            if (owner["dispatch"], owner["terminal"]) != (dispatch, terminal) or owner["stage"] == "Releasing":
                raise SessionMismatch(f"This session cannot end the coder round for issue {issue}.")
            release = self.release_operation(issue)
            if release and any(
                target["role"] == "coder" and (target["session"]["dispatch"], target["session"]["terminal"])
                == (dispatch, terminal) for target in release["targets"]
            ):
                raise RoundConflict("This coder round is being released.")
            if previous and pushed and previous.head_sha == pushed:
                raise RoundConflict("A new coding round must push a new head before handing off CI.")
            if self._connection.execute("SELECT 1 FROM leases WHERE issue = ? AND role != 'coder'", (issue,)).fetchone():
                raise RoundConflict("Finish any reviewer or advisor lease before ending the coder round.")
            same_tier = previous and previous.tier == owner["tier"]
            self._connection.execute(
                "INSERT OR REPLACE INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                (repo, issue, "ci_pending" if pushed else "coding", pushed, branch, worktree,
                 previous.ci_rounds if same_tier else 0, owner["tier"], self._clock(), owner["host"], dispatch,
                 terminal, blocked, previous.fix_rounds if same_tier else 0, owner["route"]),
            )
            self.delete_lease(issue, "coder", log=("ended", "handed off to loop"))

    def match_unleased_round(self, current):
        return (self.ticket_round(*current.key) == current and not self._connection.execute(
            "SELECT 1 FROM leases WHERE repository = ? AND issue = ?", current.key).fetchone())

    def settle_round_ci(self, current, state, *, notes=None, blocked=None):
        with self._transaction(immediate=True):
            if current.state != "ci_pending" or not self.match_unleased_round(current):
                return False
            self._connection.execute(
                "UPDATE tickets SET state = ?, ci_rounds = ci_rounds + ?, updated_at = ?, notes = ?, blocked = ? "
                "WHERE repository = ? AND issue = ?",
                (state, int(state == "ci_failed" and blocked is None), self._clock(), notes, blocked, *current.key),
            )
            return True

    def open_round_lease(self, current, session, *, managed, base):
        with self._transaction(immediate=True):
            if current.state not in ("ci_failed", "fix") or not self.match_unleased_round(current):
                return any(lease.issue == current.issue and lease.role == "coder" and lease.session == session
                           for lease in self.list_leases())
            self.open_lease(current.issue, "coder", repository=current.repository, stage="Coding", session=session,
                            managed=managed, log="started")
            record_session_base(self, current.issue, session.dispatch, base)
            self._connection.execute("UPDATE tickets SET state = 'coding', updated_at = ? WHERE repository = ? AND issue = ?",
                                     (self._clock(), *current.key))
            return True

    def open_review_lease(self, current, session, *, managed, fallback):
        with self._transaction(immediate=True):
            if current.state not in ("ci_green", "reviewing") or not self.match_unleased_round(current):
                return any(lease.issue == current.issue and lease.role == "reviewer" and lease.session == session
                           for lease in self.list_leases())
            if current.coder_route:
                write_head_author(self, current.issue, current.head_sha, current.coder_route)
            self.open_lease(current.issue, "reviewer", repository=current.repository, stage="Reviewing",
                            session=session, commit=current.head_sha, managed=managed, same_model_fallback=fallback,
                            log=("reviewer_started", current.head_sha[:7]))
            self._connection.execute("UPDATE tickets SET state = 'reviewing', updated_at = ? "
                                     "WHERE repository = ? AND issue = ?", (self._clock(), *current.key))
            return True

    def clear_review(self, current):
        with self._transaction(immediate=True):
            if current.state == "ci_green" and self.match_unleased_round(current):
                self._connection.execute("UPDATE tickets SET state = 'push', updated_at = ? "
                                         "WHERE repository = ? AND issue = ?", (self._clock(), *current.key))

    def record_verdict(self, repo, issue, verdict, commit, findings, *, dispatch, terminal, log):
        with self.owned_lease(issue, "reviewer", dispatch=dispatch, terminal=terminal):
            self._connection.execute("INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?, ?, ?, ?)",
                                     (repo, issue, commit, verdict, findings, self._clock()))
            current = self.ticket_round(repo, issue)
            routed = bool(current and current.state == "reviewing" and current.head_sha == commit)
            if routed:
                self._connection.execute(
                    "UPDATE tickets SET state = ?, fix_rounds = fix_rounds + ?, notes = ?, updated_at = ? "
                    "WHERE repository = ? AND issue = ?",
                    ("fix" if verdict == "FIX" else "push", int(verdict == "FIX"),
                     findings if verdict == "FIX" else None, self._clock(), repo, issue))
            self.delete_lease(issue, "reviewer", log=log)
            return routed

    def forget_ticket_round(self, repo, issue):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM tickets WHERE repository = ? AND issue = ? "
                                     "AND NOT EXISTS (SELECT 1 FROM leases WHERE issue = ?)", (repo, issue, issue))
