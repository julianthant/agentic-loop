import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import time

from .authors import NOW, record_session_base
from .columns import known
from .database import connect
from .errors import StoreError
from .leases import ProjectStore
from .ticket_row import TicketRound

LAUNCHES = """SELECT request, slot, dispatch, host, terminal, worktree, pane, execution_host, agent, account, route, reserved_at, settled_at, uncertain, exited_at,
        (SELECT result FROM fleet_checks WHERE kind = request) AS start
    FROM seat_reservations LEFT JOIN worker_exits USING (dispatch, host, terminal) ORDER BY reserved_at"""
CONTROLS = """SELECT 1 FROM review_attempts WHERE issue = :issue
    UNION ALL SELECT 1 FROM release_operations WHERE issue = :issue AND NOT finished
    UNION ALL SELECT 1 FROM hold_operations WHERE issue = :issue"""


PROJECT_EXITS = """SELECT dispatch, exited_at FROM worker_exits WHERE issue = :issue AND exited_at IS NOT NULL
    UNION ALL SELECT dispatch, at FROM events WHERE issue = :issue AND kind = 'worker_exited'"""

RECORDED = " UNION ".join(f"SELECT dispatch FROM {table} WHERE issue = :issue AND dispatch != ''" for table in (
    "worker_exits", "events", "outcome_sessions", "prior_lease_seats"))


class Unproven(StoreError):
    pass


@dataclass(frozen=True)
class Launch:
    role: str
    request: str
    dispatch: str | None
    host: str | None
    terminal: str | None
    worktree: str | None
    pane: str | None
    execution_host: str | None
    agent: str
    account: str
    route: str
    reserved_at: float
    settled_at: float | None
    uncertain: str | None
    exited_at: float | None
    start: dict
    first_exit: float | None = None


@dataclass(frozen=True)
class History:
    sessions: tuple[dict, ...]
    round: TicketRound | None
    leased: bool
    controlled: bool
    launches: tuple[Launch, ...]
    shared: bool
    unresolved: bool
    unlinked: bool
    starts: dict[str, tuple[str, float]]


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
    launches, shared, elsewhere = [], False, {}
    recorded = {row["dispatch"] for row in _rows(project, RECORDED, {"issue": issue})}
    for row in _rows(accounts, LAUNCHES):
        owner = _owner(row.pop("slot"))
        ours = owner is not None and owner[:2] == (Path(database).resolve(), issue)
        here = bool(state and row["host"] in (None, state.host) and row["worktree"]
                    and Path(row["worktree"]).resolve() == worktree)
        if ours and (owner[2] == "coder" or here or not row["worktree"]):
            launches.append(Launch(owner[2], **row | {"start": json.loads(row["start"] or "null") or {}}))
        elif here and not ours:
            shared = True
        elif row["worktree"] and row["dispatch"] in recorded:
            elsewhere[row["dispatch"]] = (row["dispatch"], row["host"], row["terminal"])
    exits = {tuple(row.values()) for row in _rows(accounts, "SELECT dispatch, host, terminal FROM worker_exits")}
    watches = _rows(project, "SELECT dispatch, host, terminal, exited_at FROM worker_exits WHERE issue = ?", (issue,))
    custody = {launch.dispatch: (launch.dispatch, launch.host, launch.terminal) for launch in launches if launch.dispatch}
    confirmed = [*_rows(project, PROJECT_EXITS, {"issue": issue}),
                 *_rows(accounts, "SELECT dispatch, exited_at FROM exited_dispatches")]
    launches = [_bounded(launch, confirmed) for launch in launches]
    starts = {row["dispatch"]: (row["route"], row["started_at"]) for row in _rows(
        project, "SELECT dispatch, route, started_at FROM outcome_sessions WHERE issue = ?", (issue,))}
    return History(
        tuple(_rows(project, "SELECT dispatch, route, started_at, base FROM coder_sessions WHERE issue = ? ORDER BY rowid",
                    (issue,))),
        state, bool(_rows(project, "SELECT 1 FROM leases WHERE issue = ?", (issue,))),
        bool(_rows(project, CONTROLS, {"issue": issue})), tuple(launches), shared,
        _unresolved(custody, elsewhere, exits, watches), bool(recorded - custody.keys() - elsewhere.keys()),
        starts)


def _bounded(launch, confirmed):
    if launch.exited_at is None:
        return launch
    exits = [launch.exited_at, *(row["exited_at"] for row in confirmed if row["dispatch"] == launch.dispatch)]
    return replace(launch, first_exit=min(exits), exited_at=max(exits))


def _unresolved(custody, elsewhere, exits, watches):
    known_at = elsewhere | custody
    watched = {(watch["dispatch"], watch["host"], watch["terminal"]): watch["exited_at"] for watch in watches}
    if any(worker[0] in known_at and worker != known_at[worker[0]] for worker in exits | watched.keys()):
        return True
    return any(exited_at is None and worker[0] in custody and worker not in exits for worker, exited_at in watched.items())


def inspect_history(accounts_path, database, repo, issue):
    try:
        with (closing(connect(accounts_path, read_only=True)) as accounts,
              closing(connect(database, read_only=True)) as project):
            return read_history(accounts, project, database, repo, issue)
    except sqlite3.Error as error:
        raise StoreError(f"review history is unreadable: {error}") from error


@contextmanager
def unmigrated_project(path):
    if not Path(path).is_file():
        raise StoreError("the project has no saved Fleet records")
    try:
        with closing(connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            yield ProjectStore(connection, time)
    except sqlite3.Error as error:
        raise StoreError(f"Project database error: {error}") from error


def _recovered(connection, issue, commit, digest):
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
        for dispatch, base in proof.bases.items():
            if not record_session_base(store, issue, dispatch, base):
                raise StoreError("a starting commit was recorded by someone else; inspect it again")
            project.execute(f"INSERT INTO base_recoveries VALUES (?, ?, ?, ?, ?, ?, {NOW})",
                            (issue, dispatch, base, commit, proof.digest, json.dumps(proof.evidence, sort_keys=True)))
        return True
