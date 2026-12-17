import json

from . import ticket_capacity
from .authors import write_head_author
from .columns import known
from .errors import StoreError
from .landing import GATE_DONE, LandingRounds
from .lease_rows import LeaseNotFound, LeaseSession, SessionMismatch
from .owned import OwnedResources
from .parked import PARKED_SCHEMA, RESET_WAKING_STAGE, ParkedCoders
from .review_attempts import ReviewAttempts, migrate_attempts
from .ticket_row import TicketRound
from .verdicts import VERDICT_STAGE, Verdicts, migrate_verdicts, publication_hold

TICKETS_SCHEMA = """CREATE TABLE IF NOT EXISTS tickets (
    repository TEXT NOT NULL, issue INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('coding', 'ci_pending', 'ci_failed', 'ci_green', 'reviewing', 'fix', 'push',
                                            'landing', 'landing_retry', 'landing_check')),
    head_sha TEXT, branch TEXT NOT NULL, worktree TEXT NOT NULL,
    ci_rounds INTEGER NOT NULL, tier TEXT NOT NULL, updated_at REAL NOT NULL,
    host TEXT NOT NULL, dispatch TEXT NOT NULL, terminal TEXT NOT NULL,
    blocked TEXT, notes TEXT, fix_rounds INTEGER NOT NULL DEFAULT 0,
    coder_route TEXT, source TEXT, reviewed_sha TEXT, landing_base TEXT, failure TEXT,
    resume_rounds INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repository, issue)
)"""


def migrate_tickets(connection):
    columns = [row["name"] for row in connection.execute("PRAGMA table_info(tickets)")]
    if columns and "landing_base" not in columns:
        connection.execute("ALTER TABLE tickets RENAME TO tickets_v1")
        connection.execute(TICKETS_SCHEMA)
        kept = ", ".join(columns)
        connection.execute(f"INSERT INTO tickets ({kept}) SELECT {kept} FROM tickets_v1")
        connection.execute("DROP TABLE tickets_v1")
        connection.execute(
            "UPDATE tickets SET coder_route = (SELECT route FROM coder_sessions WHERE coder_sessions.issue = tickets.issue "
            "ORDER BY started_at DESC LIMIT 1) WHERE coder_route IS NULL")
    connection.execute(TICKETS_SCHEMA)
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(tickets)")}
    for name, kind in (("failure", "TEXT"), ("resume_rounds", "INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:
            connection.execute(f"ALTER TABLE tickets ADD COLUMN {name} {kind}")
    connection.execute(PARKED_SCHEMA)
    connection.execute(RESET_WAKING_STAGE)
    migrate_verdicts(connection)
    migrate_attempts(connection)


class RoundConflict(StoreError):
    pass


SETTLING = ("ci_green", "reviewing")
PUBLISHING = ("ci_pending", *SETTLING)


class TicketRounds(ReviewAttempts, Verdicts, LandingRounds, OwnedResources, ParkedCoders):
    def ticket_round(self, repo, issue):
        row = self._connection.execute("SELECT * FROM tickets WHERE repository = ? AND issue = ?", (repo, issue)).fetchone()
        return TicketRound(**known(TicketRound, row)) if row else None

    def ticket_rounds(self, repo):
        return {row["issue"]: TicketRound(**known(TicketRound, row)) for row in self._connection.execute(
            "SELECT * FROM tickets WHERE repository = ?", (repo,))}

    def handoff_owner(self, repo, issue, *, dispatch, terminal):
        owner = self._connection.execute(
            "SELECT * FROM leases WHERE repository = ? AND issue = ? AND role = 'coder'", (repo, issue)).fetchone()
        if owner is None:
            return None
        if (owner["dispatch"], owner["terminal"]) != (dispatch, terminal) or owner["stage"] == "Releasing":
            raise SessionMismatch(f"This session cannot end the coder round for issue {issue}.")
        for target in (self.release_operation(issue) or {}).get("targets", ()):
            session = target["session"]
            if (target["role"], session["dispatch"], session["terminal"]) == ("coder", dispatch, terminal):
                raise RoundConflict("This coder round is being released.")
        return owner

    def complete_round(self, repo, issue, *, dispatch, terminal, branch, worktree, pushed=None, blocked=None,
                       recheck=None, same_head=None, tree_change=None):
        with self._transaction(immediate=True):
            previous = self.ticket_round(repo, issue)
            owner = self.handoff_owner(repo, issue, dispatch=dispatch, terminal=terminal)
            if (owner is None and previous and (previous.dispatch, previous.terminal, previous.branch, previous.worktree,
                                                previous.blocked) == (dispatch, terminal, branch, worktree, blocked)
                    and (blocked is not None or previous.head_sha == pushed)):
                return self.require_environment(issue, "coder", dispatch=dispatch, terminal=terminal)
            if owner is None:
                raise LeaseNotFound(f"No coder lease for issue {issue}.")
            repeated = previous and pushed and previous.head_sha == pushed
            reuse = repeated and same_head and same_head[0] == previous and previous.source != "landing"
            gate = bool(previous and previous.source == "gate" and repeated)
            failure = json.loads(previous.failure or "{}") if previous else {}
            fresh = bool((metadata := previous and previous.source == "landing" and failure.get("metadata")) and pushed and not repeated and tree_change and tree_change[0] == failure["head"] == previous.head_sha and previous.branch == branch and tree_change[1])
            if metadata and not fresh and pushed and not repeated and (not failure.get("prepared") or not tree_change or tree_change[1] is None
                    or (previous.branch, previous.worktree, previous.head_sha) != (branch, worktree, failure["head"])):
                raise RoundConflict("Confirm this round with fleet done --prepare-metadata before pushing, or push a tree change on top of the failed head.")
            if repeated and not gate:
                verdict = self.canonical_verdict(repo, issue, pushed)
                if (previous.source == "review" or (verdict and (verdict.verdict == "FIX" or reuse))
                        or not (reuse or (recheck and previous.source == "ci"))):
                    raise RoundConflict("A new coding round must push a new head before handing off CI.")
            if self._connection.execute("SELECT 1 FROM leases WHERE issue = ? AND role != 'coder' UNION ALL "
                                        "SELECT 1 FROM review_attempts WHERE issue = ?", (issue, issue)).fetchone():
                raise RoundConflict("Finish any reviewer or advisor lease before ending the coder round.")
            same_tier = previous and previous.tier == owner["tier"]
            landing = previous and previous.source in ("landing", "gate") and not fresh
            next_state = ("landing_check" if landing else "ci_pending") if pushed else "coding"
            if reuse:
                next_state = same_head[1]
            elif gate:
                next_state = "landing"
                if failure.get("prepared"):
                    recheck = previous.failure
            self._connection.execute(
                "INSERT OR REPLACE INTO tickets (repository, issue, state, head_sha, branch, worktree, ci_rounds, tier, "
                "updated_at, host, dispatch, terminal, blocked, fix_rounds, coder_route, reviewed_sha, landing_base, "
                "failure, resume_rounds, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (repo, issue, next_state, pushed, branch, worktree,
                 previous.ci_rounds if same_tier else 0, owner["tier"], self._clock(), owner["host"], dispatch,
                 terminal, blocked, previous.fix_rounds if same_tier else 0, previous.coder_route if reuse else owner["route"],
                 previous.reviewed_sha if landing else None, previous.landing_base if landing and (gate or not repeated) else None,
                 previous.failure if metadata and not fresh else recheck if repeated else None,
                 previous.resume_rounds if same_tier and blocked else 0, f"{GATE_DONE} {self._clock()}" if gate else None),
            )
            if blocked and previous and (metadata or previous.source == "gate" or blocked == ticket_capacity.WAITING):
                self.keep_round_context(previous)
            self.own_worktree(issue, owner["host"], worktree, branch)
            if pushed:
                self.record_owned(issue, "remote_branch", "", branch)
                self.park_coder(owner, self._clock(), json.loads(owner["harness"] or "{}").get("context_tokens"))
            elif parked := self.parked_coder(issue):
                self.forget_parked_coder(parked)
            self.delete_lease(issue, "coder", log=("ended", "handed off to loop"))

    def match_unleased_round(self, current):
        return (self.ticket_round(*current.key) == current and not self._connection.execute(
            "SELECT 1 FROM leases WHERE repository = ? AND issue = ?", current.key).fetchone())

    def reset_round_ci_count(self, current, *, notes):
        with self._transaction(immediate=True):
            if self.match_unleased_round(current):
                self._connection.execute("UPDATE tickets SET ci_rounds = 0, updated_at = ?, notes = ? "
                                         "WHERE repository = ? AND issue = ?", (self._clock(), notes, *current.key))

    def reset_round_fix_count(self, current):
        with self._transaction(immediate=True):
            if current.state == "fix" and self.match_unleased_round(current):
                self._connection.execute("UPDATE tickets SET fix_rounds = 0, updated_at = ? "
                                         "WHERE repository = ? AND issue = ?", (self._clock(), *current.key))

    def settle_round_ci(self, current, state, *, notes=None, blocked=None, failure=None):
        with self._transaction(immediate=True):
            if current.state != "ci_pending" or not self.match_unleased_round(current):
                return False
            if state == "ci_green" and blocked is None:
                blocked = current.blocked
            self._connection.execute(
                "UPDATE tickets SET state = ?, ci_rounds = ci_rounds + ?, updated_at = ?, notes = ?, blocked = ?, failure = ? "
                "WHERE repository = ? AND issue = ?",
                (state, int(state == "ci_failed" and blocked is None), self._clock(), notes, blocked,
                 failure if state == "ci_failed" else current.failure, *current.key),
            )
            return True

    def reconcile_verdict(self, current, head, legacy, session=None):
        with self._transaction(immediate=True):
            return self._reconcile_verdict(current, head, legacy, session)

    def _reconcile_verdict(self, current, head, legacy, session):
        repo, issue = current.key
        lease = None
        if session is not None:
            lease = self._connection.execute(
                'SELECT "commit" FROM leases WHERE issue = ? AND role = \'reviewer\' AND stage = ? AND dispatch = ? '
                "AND terminal = ?", (issue, VERDICT_STAGE, session.dispatch, session.terminal)).fetchone()
            if lease is None:
                return "stale"
            if self.answer_pending(issue, "reviewer"):
                return "custody"
        sha = lease["commit"] if lease else current.head_sha
        state = self.ticket_round(repo, issue)
        stored = self.canonical_verdict(repo, issue, sha)
        url = stored and stored.url or next((found for _, _, found in legacy if found), None)
        if state is None or state.head_sha != sha or state.state not in PUBLISHING:
            if not lease:
                return "stale"
            if stored and not url and agrees(stored, legacy):
                return "publish"
            return self._end_verdict_lease(issue, session)
        if len({(verdict, findings) for verdict, findings, _ in legacy}) > 1 or stored and not agrees(stored, legacy):
            self.hold_round(state, disagreement(sha), replace=publication_hold(sha))
            return "held"
        if state.blocked in (disagreement(sha), url and publication_hold(sha)):
            self._connection.execute("UPDATE tickets SET blocked = NULL, updated_at = ? WHERE repository = ? "
                                     "AND issue = ? AND blocked = ?", (self._clock(), repo, issue, state.blocked))
            state = self.ticket_round(repo, issue)
        if state.blocked:
            return "held"
        if not stored and not legacy:
            return "none"
        if state.state not in SETTLING:
            if not lease:
                return "pending"
            if not url:
                return "publish"
            self.publish_verdict(repo, issue, sha, url)
            return self._end_verdict_lease(issue, session)
        if self._custody(issue, session):
            return "custody"
        if not url:
            return "publish"
        if head is None:
            return "wait"
        if head != sha:
            self.hold_round(state, moved(state, head))
            if lease:
                self._end_verdict_lease(issue, session)
            return "held"
        self.adopt_legacy(repo, issue, sha, state.tier, legacy)
        self.publish_verdict(repo, issue, sha, url)
        self._connection.execute("DELETE FROM review_attempts WHERE issue = ? AND phase = 'claimed'", (issue,))
        self._route_verdict(repo, issue, sha)
        if lease:
            self._end_verdict_lease(issue, session)
        return "settled"

    def _custody(self, issue, session):
        if self._connection.execute("SELECT 1 FROM review_attempts WHERE issue = ? AND phase = 'starting'",
                                    (issue,)).fetchone() or self.answer_pending(issue, "reviewer"):
            return True
        return any(lease.role != "reviewer" or lease.stage != VERDICT_STAGE or lease.session != session
                   for lease in self.list_leases() if lease.issue == issue)

    def _end_verdict_lease(self, issue, session):
        self.delete_lease(issue, "reviewer", session=session, log=("ended", "verdict delivered"))
        return "released"

    def redirect_wait(self, accounts, database, current, reason):
        issue = current.issue
        pending = accounts.execute("""
            SELECT json_extract(slot, '$[2]'), dispatch, uncertain FROM seat_reservations
            WHERE (settled_at IS NULL OR uncertain IS NOT NULL)
              AND json_extract(slot, '$[0]') = ? AND json_extract(slot, '$[1]') = ?""", (database, issue))
        with self._transaction(immediate=True):
            for role, dispatch, uncertain in pending:
                if uncertain is not None or not self._connection.execute(
                        "SELECT 1 FROM prior_lease_seats WHERE (issue, role, dispatch) = (?, ?, ?)",
                        (issue, role, dispatch)).fetchone():
                    raise RoundConflict("A worker start is pending.")
            if current.state != "coding" or not self.match_unleased_round(current):
                raise RoundConflict("The coding round changed or gained a lease.")
            if self.pending_control(issue):
                raise RoundConflict("Resolve the outstanding release, review, hold or question first.")
            if current.blocked != reason:
                self._connection.execute("UPDATE tickets SET blocked = ?, updated_at = ? WHERE repository = ? "
                                         "AND issue = ?", (reason, self._clock(), *current.key))

    def pending_control(self, issue):
        return (self.release_operation(issue) or self.review_attempt(issue) or self.hold(issue) or self.hold_operations(issue)
                or self._connection.execute("SELECT 1 FROM questions WHERE issue = ?", (issue,)).fetchone())

    def clear_blocked_handoff(self, repo, issue):
        self._connection.execute("UPDATE tickets SET blocked = NULL, updated_at = ? WHERE repository = ? AND issue = ? "
                                 "AND state = 'coding' AND blocked IS NOT NULL", (self._clock(), repo, issue))

    def claim_loop_review(self, current, request, dead=None):
        with self._transaction(immediate=True):
            if self._can_review(current, dead):
                return self._claim_attempt(current.issue, current.head_sha, request, dead and dead.dispatch)

    def admit_loop_review(self, current, request, dead=None, legacy=()):
        with self._transaction(immediate=True):
            if dead is None and self.verdict_blocks_review(current, legacy):
                return False
            return self._can_review(current, dead) and self._admit_attempt(
                current.issue, current.head_sha, request, dead and dead.dispatch)

    def _can_review(self, current, dead):
        if dead is not None:
            return self.match_dead_review(current, dead)
        return current.state in SETTLING and self.match_unleased_round(current)

    def open_review_lease(self, current, session, request, *, managed, fallback, legacy=()):
        with self._transaction(immediate=True):
            if self._reconcile_verdict(current, None, legacy, None) != "none":
                return False
            if (current.state not in SETTLING or not self.match_unleased_round(current)
                    or not self.bind_attempt(current.issue, request, current.head_sha, session.dispatch)):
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
        if self.ticket_round(*current.key) != current or current.state != "reviewing":
            return False
        leases = [(lease.role, lease.session, lease.commit) for lease in self.list_leases()
                  if lease.issue == current.issue]
        return leases == [("reviewer", session, current.head_sha)]

    def replace_review_lease(self, current, old, session, request, *, fallback):
        with self._transaction(immediate=True):
            if (not self.match_dead_review(current, old)
                    or not self.bind_attempt(current.issue, request, current.head_sha, session.dispatch)):
                return any(lease.issue == current.issue and lease.role == "reviewer" and lease.session == session
                           for lease in self.list_leases())
            self.replace_session(current.issue, "reviewer", session, previously=old, same_model_fallback=fallback,
                                 log=("reviewer_started", current.head_sha[:7]))
            self._connection.execute("UPDATE leases SET updated_at = ?, restarts = restarts + 1 WHERE issue = ? "
                                     "AND role = 'reviewer'", (self._clock(), current.issue))
            return True

    def give_up_review(self, current, session, reason):
        with self._transaction(immediate=True):
            if not self.match_dead_review(current, session) or self.canonical_verdict(*current.key, current.head_sha):
                return False
            self.hold_round(current, reason)
            return self.delete_lease(current.issue, "reviewer", session=session, log=("ended", reason))

    def clear_review(self, current):
        with self._transaction(immediate=True):
            if current.state == "ci_green" and self.match_unleased_round(current):
                self._connection.execute("UPDATE tickets SET state = 'push', updated_at = ? "
                                         "WHERE repository = ? AND issue = ?", (self._clock(), *current.key))

    def record_verdict(self, repo, issue, verdict, commit, findings, *, dispatch, terminal, log):
        with self._transaction(immediate=True):
            reply = super().record_verdict(repo, issue, verdict, commit, findings, dispatch=dispatch,
                                           terminal=terminal, log=log)
            if not reply.get("legacy"):
                return reply
            lease = self._connection.execute('SELECT "commit" FROM leases WHERE issue = ? AND role = \'reviewer\'',
                                             (issue,)).fetchone()
            current = self.ticket_round(repo, issue)
            if (not commit or lease["commit"] != commit or not current or current.head_sha != commit
                    or current.state not in ("ci_pending", "ci_green") or self.canonical_verdict(repo, issue, commit)):
                return reply
            self._connection.execute(
                "INSERT INTO verdicts VALUES (?, ?, ?, ?, ?, ?, ?, 'legacy', ?, ?, NULL, NULL, 0, 0)",
                (repo, issue, commit, verdict, findings, self._clock(), current.tier, dispatch, terminal))
            self.set_stage(issue, "reviewer", VERDICT_STAGE, commit)
            session = next(row.session for row in self.list_leases() if row.issue == issue and row.role == "reviewer")
            self._write_event(issue, "reviewer", session, log)
            return self.canonical_verdict(repo, issue, commit).reply()

    def answer_pending(self, issue, role):
        return self._connection.execute("SELECT 1 FROM questions WHERE issue = ? AND role = ? AND answer IS NOT NULL",
                                        (issue, role)).fetchone() is not None

    def recoverable_hold(self, issue):
        return self.question_holds().get(issue) == "reviewer" and (issue, "reviewer") in self.answered_leases()

    def hold_round(self, current, reason, *, replace=None):
        with self._transaction(immediate=True):
            self._connection.execute("UPDATE tickets SET blocked = ?, updated_at = ? WHERE repository = ? AND issue = ? "
                                     "AND head_sha = ? AND (blocked IS NULL OR blocked = ?)",
                                     (reason, self._clock(), *current.key, current.head_sha, replace))

    def settle_merged(self, current, number, log=None):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self.forget_ticket_round(*current.key)
            self.retain_merged_pull(current.issue, number)
            self._write_event(current.issue, "coder", LeaseSession(current.dispatch, current.terminal, current.host, "",
                              current.coder_route or "", current.tier), log or ("ended", f"PR #{number} merged"))
            return True

    def forget_ticket_round(self, repo, issue):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM tickets WHERE repository = ? AND issue = ? "
                                     "AND NOT EXISTS (SELECT 1 FROM leases WHERE issue = ?)", (repo, issue, issue))
            self._connection.execute("DELETE FROM review_attempts WHERE issue = ? AND owner = 'loop' AND NOT EXISTS "
                                     "(SELECT 1 FROM tickets WHERE repository = ? AND issue = ?)", (issue, repo, issue))


def agrees(verdict, legacy):
    return all((found, findings) == (verdict.verdict, verdict.findings.strip()) for found, findings, _ in legacy)


def disagreement(sha):
    return f"Trusted comments disagree on the verdict for {sha[:7]}: choose one."


def moved(current, head):
    return (f"{current.branch} moved from the handed-off {current.head_sha[:7]} to {head[:7]}. "
            "Hand off the new head or requeue the ticket.")
