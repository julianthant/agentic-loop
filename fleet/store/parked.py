"""Coder terminals retained between rounds without retaining their lease."""

from dataclasses import dataclass

from . import seats
from .conflicts import BASE_CONFLICT, RETIRE_CONFLICT
from .accounts import _account_usage
from .lease_rows import LeaseSession

HANDOFF_TOKENS = 350_000
WAKING_STAGE = "Waking"

PARKED_SCHEMA = """CREATE TABLE IF NOT EXISTS parked_coders (
    issue INTEGER PRIMARY KEY,
    dispatch TEXT NOT NULL,
    terminal TEXT NOT NULL,
    host TEXT NOT NULL,
    account TEXT NOT NULL,
    route TEXT NOT NULL,
    tier TEXT NOT NULL,
    parked_at REAL NOT NULL,
    context_tokens INTEGER,
    closed INTEGER NOT NULL DEFAULT 0,
    wake_request TEXT
)"""
RESET_WAKING_STAGE = f"""CREATE TRIGGER IF NOT EXISTS stage_replaced_waking_coder
    AFTER UPDATE OF dispatch, terminal, host ON leases
    WHEN OLD.role = 'coder' AND OLD.stage = '{WAKING_STAGE}' AND NEW.stage = '{WAKING_STAGE}'
         AND (OLD.dispatch, OLD.terminal, OLD.host) != (NEW.dispatch, NEW.terminal, NEW.host)
    BEGIN UPDATE leases SET stage = 'Coding' WHERE issue = NEW.issue AND role = NEW.role; END"""
SESSION = ("dispatch", "terminal", "host", "account", "route", "tier")


@dataclass(frozen=True)
class ParkedCoder:
    issue: int
    session: LeaseSession
    parked_at: float
    context_tokens: int | None
    closed: bool
    wake_request: str | None


class ParkedCoders:
    def require_environment(self, issue, role, *, dispatch, terminal):
        with self._transaction(immediate=True):
            parked = self.parked_coder(issue) if role == "coder" else None
            if parked and not parked.closed and (parked.session.dispatch, parked.session.terminal) == (dispatch, terminal):
                return
            with self.owned_lease(issue, role, dispatch=dispatch, terminal=terminal):
                return

    def update_lifecycle(self, issue, role, dispatch, terminal, event):
        with self._transaction(immediate=True):
            parked = self.parked_coder(issue) if role == "coder" else None
            if (parked and not parked.closed and parked.wake_request is None
                    and (parked.session.dispatch, parked.session.terminal) == (dispatch, terminal)):
                return
            with self.owned_lease(issue, role, dispatch=dispatch, terminal=terminal):
                self._record_turn(issue, role, event)

    def park_coder(self, owner, at, context_tokens):
        self._connection.execute(
            "INSERT OR REPLACE INTO parked_coders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
            (owner["issue"], *(owner[field] for field in SESSION), at, context_tokens),
        )

    def parked_coder(self, issue):
        row = self._connection.execute("SELECT * FROM parked_coders WHERE issue = ?", (issue,)).fetchone()
        return self._parked(row) if row else None

    def parked_coders(self):
        return {row["issue"]: self._parked(row) for row in self._connection.execute("SELECT * FROM parked_coders")}

    @staticmethod
    def _parked(row):
        return ParkedCoder(row["issue"], LeaseSession(*(row[field] for field in SESSION)),
                           row["parked_at"], row["context_tokens"], bool(row["closed"]), row["wake_request"])

    def forget_parked_coder(self, parked):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM parked_coders WHERE issue = ? AND dispatch = ? AND parked_at = ?",
                                     (parked.issue, parked.session.dispatch, parked.parked_at))

    def mark_parked_closed(self, parked):
        with self._transaction(immediate=True):
            self._connection.execute(
                "UPDATE parked_coders SET closed = 1 WHERE issue = ? AND dispatch = ? AND parked_at = ?",
                (parked.issue, parked.session.dispatch, parked.parked_at),
            )

    def begin_parked_wake(self, current, parked, request, *, managed):
        with self._transaction(immediate=True):
            if parked != self.parked_coder(parked.issue) or not self.match_unleased_round(current):
                return False
            if not self.open_round_lease(current, parked.session, managed=managed, base=None, stage=WAKING_STAGE):
                return False
            self._connection.execute("UPDATE parked_coders SET wake_request = ? WHERE issue = ?",
                                     (request, parked.issue))
            return True

    def finish_parked_wake(self, parked, *, cancelled=False, retire=False):
        with self._transaction(immediate=True):
            if self.parked_coder(parked.issue) != parked:
                return
            if cancelled:
                current = self._session(parked.issue, "coder")
                if current is not None and current.worker_identity != parked.session.worker_identity:
                    self.forget_parked_coder(parked)
                    return
                self.delete_lease(parked.issue, "coder", session=parked.session, log=("ended", "wake cancelled"))
                self._connection.execute(
                    "UPDATE tickets SET state = CASE source WHEN 'review' THEN 'fix' WHEN 'landing' THEN 'landing_retry' WHEN 'gate' THEN 'landing_retry' "
                    "ELSE 'ci_failed' END, source = NULL, "
                    "blocked = CASE WHEN source = 'ci' AND blocked IS NULL AND notes LIKE 'Merge base %' THEN ? "
                    "ELSE blocked END WHERE issue = ? AND state = 'coding' AND source IS NOT NULL",
                    (BASE_CONFLICT, parked.issue),
                )
                if retire:
                    self._connection.execute(RETIRE_CONFLICT, (self._clock(), parked.issue))
                self.mark_parked_closed(parked)
            else:
                self._connection.execute("UPDATE leases SET stage = 'Coding' WHERE issue = ? AND role = 'coder' "
                                         "AND dispatch = ? AND stage = ?", (parked.issue, parked.session.dispatch, WAKING_STAGE))
                self.forget_parked_coder(parked)


def seat_while(store, request, key, route, *, now, slot, accounts, lifetime, decide, bind):
    """Serialize a lease bind with other seat admissions without leaving a launch reservation."""
    from . import read_seat_occupancy

    def reserve(connection):
        row = connection.execute("SELECT * FROM accounts WHERE (host, agent, account) = (?, ?, ?)",
                                 (key.host, key.agent, key.account)).fetchone()
        reason = seats.admit(connection, request, key, route, row and _account_usage(row, now), now=now,
                             occupancy=lambda databases, candidates, gone: read_seat_occupancy(
                                 slot, now, accounts, lifetime, databases, candidates, gone),
                             decide=decide, slot=slot)
        if reason:
            return reason
        bound = bind()
        seats.settle(connection, request, now)
        return None if bound else "ticket changed"

    return store.reservations(reserve)
