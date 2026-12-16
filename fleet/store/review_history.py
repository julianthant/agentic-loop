import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .authors import NOW, record_session_base
from .columns import known
from .database import connect
from .errors import StoreError
from .ticket_row import TicketRound

RECEIPTS = """CREATE TABLE IF NOT EXISTS base_recoveries (
    issue INTEGER NOT NULL, dispatch TEXT NOT NULL, base TEXT NOT NULL, "commit" TEXT NOT NULL,
    proof TEXT NOT NULL, evidence TEXT NOT NULL, recovered_at REAL NOT NULL, PRIMARY KEY (issue, dispatch))"""
LAUNCHES = """SELECT request, slot, dispatch, host, terminal, worktree, route, reserved_at, settled_at, uncertain, exited_at,
        (SELECT result FROM fleet_checks WHERE kind = request) AS start
    FROM seat_reservations LEFT JOIN worker_exits USING (dispatch, host, terminal) ORDER BY reserved_at"""
CONTROLS = """SELECT 1 FROM review_attempts WHERE issue = :issue
    UNION ALL SELECT 1 FROM release_operations WHERE issue = :issue AND NOT finished
    UNION ALL SELECT 1 FROM hold_operations WHERE issue = :issue"""


class Unproven(StoreError):
    pass


@dataclass(frozen=True)
class Launch:
    request: str
    dispatch: str | None
    host: str | None
    terminal: str | None
    worktree: str | None
    route: str
    reserved_at: float
    settled_at: float | None
    uncertain: str | None
    exited_at: float | None
    start: dict


@dataclass(frozen=True)
class History:
    sessions: tuple[dict, ...]
    round: TicketRound | None
    leased: bool
    controlled: bool
    launches: tuple[Launch, ...]
    shared: bool


@dataclass(frozen=True)
class Proof:
    digest: str
    bases: dict[str, str]
    evidence: dict


def _rows(connection, statement, values=()):
    cursor = connection.execute(statement, values)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def _owner(slot):
    slot = json.loads(slot or "null")
    return (Path(slot[0]).resolve(), slot[1], slot[2]) if slot else None


def read_history(accounts, project, database, repo, issue):
    rounds = _rows(project, "SELECT * FROM tickets WHERE repository = ? AND issue = ?", (repo, issue))
    state = TicketRound(**known(TicketRound, rounds[0])) if rounds else None
    worktree = state and Path(state.worktree).resolve()
    launches, shared = [], False
    for row in _rows(accounts, LAUNCHES):
        owner = _owner(row.pop("slot"))
        if owner == (Path(database).resolve(), issue, "coder"):
            launches.append(Launch(**row | {"start": json.loads(row["start"] or "null") or {}}))
        elif (state and row["host"] == state.host and row["worktree"] and Path(row["worktree"]).resolve() == worktree
              and (owner is None or owner[:2] != (Path(database).resolve(), issue))):
            shared = True
    return History(
        tuple(_rows(project, "SELECT dispatch, route, started_at, base FROM coder_sessions WHERE issue = ? ORDER BY rowid",
                    (issue,))),
        state, bool(_rows(project, "SELECT 1 FROM leases WHERE issue = ?", (issue,))),
        bool(_rows(project, CONTROLS, {"issue": issue})), tuple(launches), shared)


def inspect_history(accounts_path, database, repo, issue):
    try:
        with (closing(connect(accounts_path, read_only=True)) as accounts,
              closing(connect(database, read_only=True)) as project):
            return read_history(accounts, project, database, repo, issue)
    except sqlite3.Error as error:
        raise StoreError(f"review history is unreadable: {error}") from error


def _recovered(connection, issue, commit, digest):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'base_recoveries'").fetchone():
        return False
    receipts = _rows(connection, """SELECT receipt.base AS filled, session.base FROM base_recoveries AS receipt
        LEFT JOIN coder_sessions AS session USING (issue, dispatch)
        WHERE issue = ? AND "commit" = ? AND proof = ?""", (issue, commit, digest))
    if any(row["filled"] != row["base"] for row in receipts):
        raise StoreError("a recovered starting commit no longer matches its receipt")
    return bool(receipts)


def recover_bases(accounts, store, database, repo, issue, commit, expected, prove):
    with store._transaction(immediate=True):
        project = store._connection
        if _recovered(project, issue, commit, expected):
            return False
        proof = prove(read_history(accounts, project, database, repo, issue))
        if proof.digest != expected:
            raise StoreError("the evidence changed since the inspection; inspect it again")
        project.execute(RECEIPTS)
        for dispatch, base in proof.bases.items():
            if not record_session_base(store, issue, dispatch, base):
                raise StoreError("a starting commit was recorded by someone else; inspect it again")
            project.execute(f"INSERT INTO base_recoveries VALUES (?, ?, ?, ?, ?, ?, {NOW})",
                            (issue, dispatch, base, commit, proof.digest, json.dumps(proof.evidence, sort_keys=True)))
        return True
