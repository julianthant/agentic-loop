"""Coder terminals retained between rounds without retaining their lease."""

from dataclasses import dataclass

from . import seats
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
    def park_coder(self, owner, at, context_tokens):
        self._connection.execute(
            "INSERT OR REPLACE INTO parked_coders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL)",
            (owner["issue"], *(owner[field] for field in SESSION), at, context_tokens),
        )

    def parked_coders(self):
        return {row["issue"]: ParkedCoder(row["issue"], LeaseSession(*(row[field] for field in SESSION)),
                                         row["parked_at"], row["context_tokens"], bool(row["closed"]), row["wake_request"])
                for row in self._connection.execute("SELECT * FROM parked_coders")}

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
            if parked != self.parked_coders().get(parked.issue) or not self.match_unleased_round(current):
                return False
            if not self.open_round_lease(current, parked.session, managed=managed, base=None, stage=WAKING_STAGE):
                return False
            self._connection.execute("UPDATE parked_coders SET wake_request = ? WHERE issue = ?",
                                     (request, parked.issue))
            return True

    def finish_parked_wake(self, parked, *, gone=False):
        with self._transaction(immediate=True):
            if self.parked_coders().get(parked.issue) != parked:
                return
            if gone:
                round_state = self._connection.execute("SELECT source FROM tickets WHERE issue = ?", (parked.issue,)).fetchone()
                self.delete_lease(parked.issue, "coder", session=parked.session, log=("ended", "wake target gone"))
                state = {"review": "fix", "landing": "landing_retry", "ci": "ci_failed"}[round_state["source"]]
                self._connection.execute("UPDATE tickets SET state = ?, source = NULL WHERE issue = ?", (state, parked.issue))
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
