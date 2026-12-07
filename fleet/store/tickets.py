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
    source TEXT,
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

CLAIMS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS review_claims (
        issue INTEGER PRIMARY KEY,
        sha TEXT NOT NULL,
        owner TEXT NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS release_review_claims AFTER DELETE ON leases
    WHEN OLD.role = 'reviewer' OR OLD.role = 'coder'
    BEGIN
        DELETE FROM review_claims WHERE issue = OLD.issue
            AND (OLD.role = 'reviewer' OR owner = 'coder:' || OLD.dispatch);
    END""",
)


def migrate_tickets(connection):
    columns = [row["name"] for row in connection.execute("PRAGMA table_info(tickets)")]
    if columns and "source" not in columns:
        connection.execute("ALTER TABLE tickets RENAME TO tickets_v1")
        connection.execute(TICKETS_SCHEMA)
        kept = ", ".join(columns)
        connection.execute(f"INSERT INTO tickets ({kept}) SELECT {kept} FROM tickets_v1")
        connection.execute("DROP TABLE tickets_v1")
        connection.execute(
            "UPDATE tickets SET coder_route = (SELECT route FROM coder_sessions WHERE coder_sessions.issue = tickets.issue "
            "ORDER BY started_at DESC LIMIT 1) WHERE coder_route IS NULL")
    connection.execute(TICKETS_SCHEMA)
    connection.execute(VERDICTS_SCHEMA)
    for statement in CLAIMS_SCHEMA:
        connection.execute(statement)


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
    source: str | None = None

    @property
    def key(self):
        return self.repository, self.issue


VERDICT_STAGE = "Verdict"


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
            if self._connection.execute("SELECT 1 FROM leases WHERE issue = ? AND role != 'coder' UNION ALL "
                                        "SELECT 1 FROM review_claims WHERE issue = ?", (issue, issue)).fetchone():
                raise RoundConflict("Finish any reviewer or advisor lease before ending the coder round.")
            same_tier = previous and previous.tier == owner["tier"]
            self._connection.execute(
                "INSERT OR REPLACE INTO tickets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL)",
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
            if state == "ci_green" and (stored := self.recorded_verdict(*current.key, current.head_sha)):
                self._route_verdict(current.repository, current.issue, current.head_sha, stored)
            return True

    def recorded_verdict(self, repo, issue, sha):
        row = self._connection.execute("SELECT verdict, findings FROM verdicts WHERE repository = ? AND issue = ? "
                                       "AND sha = ?", (repo, issue, sha)).fetchone()
        return (row["verdict"], row["findings"]) if row else None

    def _route_verdict(self, repo, issue, sha, stored):
        verdict, findings = stored
        fix = verdict == "FIX"
        return self._connection.execute(
            "UPDATE tickets SET state = ?, fix_rounds = fix_rounds + ?, notes = ?, updated_at = ? "
            "WHERE repository = ? AND issue = ? AND head_sha = ? AND state IN ('ci_green', 'reviewing')",
            ("fix" if fix else "push", int(fix), findings if fix else None, self._clock(), repo, issue, sha),
        ).rowcount == 1

    def block_round(self, current, reason):
        with self._transaction(immediate=True):
            if self.match_unleased_round(current):
                self._connection.execute("UPDATE tickets SET blocked = ?, updated_at = ? WHERE repository = ? "
                                         "AND issue = ?", (reason, self._clock(), *current.key))

    def open_round_lease(self, current, session, *, managed, base):
        with self._transaction(immediate=True):
            if current.state not in ("ci_failed", "fix") or not self.match_unleased_round(current):
                return any(lease.issue == current.issue and lease.role == "coder" and lease.session == session
                           for lease in self.list_leases())
            self.open_lease(current.issue, "coder", repository=current.repository, stage="Coding", session=session,
                            managed=managed, log="started")
            record_session_base(self, current.issue, session.dispatch, base)
            self._connection.execute("UPDATE tickets SET state = 'coding', source = ?, updated_at = ? "
                                     "WHERE repository = ? AND issue = ?",
                                     ("review" if current.state == "fix" else "ci", self._clock(), *current.key))
            return True

    def claim_review(self, issue, sha, owner):
        with self._transaction(immediate=True):
            claim = self._connection.execute("SELECT owner FROM review_claims WHERE issue = ?", (issue,)).fetchone()
            if claim is not None and claim["owner"] != owner:
                return False
            self._connection.execute("INSERT OR REPLACE INTO review_claims VALUES (?, ?, ?)", (issue, sha, owner))
            return True

    def claim_loop_review(self, current):
        with self._transaction(immediate=True):
            if current.state not in ("ci_green", "reviewing") or not self.match_unleased_round(current):
                return False
            return self.claim_review(current.issue, current.head_sha, "loop")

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

    def match_dead_review(self, current, session):
        return self.ticket_round(*current.key) == current and current.state == "reviewing" and any(
            lease.issue == current.issue and lease.role == "reviewer" and lease.session == session
            and lease.commit == current.head_sha for lease in self.list_leases())

    def replace_review_lease(self, current, old, session, *, fallback):
        with self._transaction(immediate=True):
            if not self.match_dead_review(current, old):
                return any(lease.issue == current.issue and lease.role == "reviewer" and lease.session == session
                           for lease in self.list_leases())
            self.replace_session(current.issue, "reviewer", session, previously=old, same_model_fallback=fallback,
                                 log=("reviewer_started", current.head_sha[:7]))
            self._connection.execute("UPDATE leases SET updated_at = ?, restarts = restarts + 1 WHERE issue = ? "
                                     "AND role = 'reviewer'", (self._clock(), current.issue))
            return True

    def clear_review(self, current):
        with self._transaction(immediate=True):
            if current.state == "ci_green" and self.match_unleased_round(current):
                self._connection.execute("UPDATE tickets SET state = 'push', updated_at = ? "
                                         "WHERE repository = ? AND issue = ?", (self._clock(), *current.key))

    def record_verdict(self, repo, issue, verdict, commit, findings, *, dispatch, terminal, log, head=None):
        with self._transaction(immediate=True):
            lease = self._connection.execute('SELECT dispatch, terminal, stage, "commit" FROM leases WHERE issue = ? '
                                             "AND role = 'reviewer'", (issue,)).fetchone()
            owned = lease is not None and (lease["dispatch"], lease["terminal"]) == (dispatch, terminal)
            stored = self.recorded_verdict(repo, issue, commit)
            if stored is None:
                if lease is None:
                    raise LeaseNotFound(f"No reviewer lease for issue {issue}.")
                if not owned:
                    raise SessionMismatch(f"Current session does not own the reviewer lease for issue {issue}.")
                stored = (verdict, findings)
                self._connection.execute("INSERT INTO verdicts VALUES (?, ?, ?, ?, ?, ?)",
                                         (repo, issue, commit, verdict, findings, self._clock()))
            reviewed = owned and lease["commit"] == commit
            routed = reviewed and head in (None, commit) and self._route_verdict(repo, issue, commit, stored)
            if reviewed and lease["stage"] != VERDICT_STAGE:
                self.set_stage(issue, "reviewer", VERDICT_STAGE, commit)
                session = next(row.session for row in self.list_leases() if row.issue == issue and row.role == "reviewer")
                self._write_event(issue, "reviewer", session, log)
            return {"verdict": stored[0], "routed": routed}

    def finish_verdict(self, issue, session):
        with self._transaction(immediate=True):
            lease = self._connection.execute("SELECT stage, dispatch, terminal FROM leases WHERE issue = ? "
                                             "AND role = 'reviewer'", (issue,)).fetchone()
            if lease and lease["stage"] == VERDICT_STAGE and (lease["dispatch"], lease["terminal"]) == (
                    session.dispatch, session.terminal):
                self.delete_lease(issue, "reviewer", session=session, log=("ended", "verdict delivered"))

    def forget_ticket_round(self, repo, issue):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM tickets WHERE repository = ? AND issue = ? "
                                     "AND NOT EXISTS (SELECT 1 FROM leases WHERE issue = ?)", (repo, issue, issue))
            self._connection.execute("DELETE FROM review_claims WHERE issue = ? AND owner = 'loop' AND NOT EXISTS "
                                     "(SELECT 1 FROM tickets WHERE repository = ? AND issue = ?)", (issue, repo, issue))
