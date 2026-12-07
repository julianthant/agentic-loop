import json
import sqlite3
from contextlib import closing
from pathlib import Path

RETIRED = "worker start request was retired; retry the command"

# A lease can change or close before the next admission sees its dispatch.
LEASE_SEAT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS prior_lease_seats (
        issue INTEGER NOT NULL, role TEXT NOT NULL, dispatch TEXT NOT NULL, PRIMARY KEY (issue, role, dispatch)
    )""",
    """CREATE TRIGGER IF NOT EXISTS remember_replaced_seat AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN INSERT OR IGNORE INTO prior_lease_seats VALUES (OLD.issue, OLD.role, OLD.dispatch); END""",
    """CREATE TRIGGER IF NOT EXISTS remember_closed_seat AFTER DELETE ON leases
    BEGIN INSERT OR IGNORE INTO prior_lease_seats VALUES (OLD.issue, OLD.role, OLD.dispatch); END""",
)


def create(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS seat_reservations (
            request TEXT PRIMARY KEY,
            agent TEXT NOT NULL,
            account TEXT NOT NULL,
            route TEXT NOT NULL,
            slot TEXT,
            dispatch TEXT,
            reserved_at REAL NOT NULL,
            settled_at REAL
        )
    """)
    connection.execute("CREATE TABLE IF NOT EXISTS served_projects (database TEXT PRIMARY KEY)")


def admit(connection, request, key, route, usage, *, occupancy, decide, now, slot=None):
    create(connection)
    databases = served(connection)
    if not databases:
        return "tracking has not registered any served projects"
    pending = [(request, agent, account, route, tuple(json.loads(slot or "null") or ()), dispatch)
               for request, agent, account, route, slot, dispatch in connection.execute(
                   "SELECT request, agent, account, route, slot, dispatch FROM seat_reservations "
                   "WHERE settled_at IS NULL")]
    live, matched = occupancy(databases, {(slot, dispatch) for _, _, _, _, slot, dispatch in pending if slot and dispatch})
    held = []
    for issued, agent, account, effective, target, dispatch in pending:
        if (target, dispatch) in matched:
            settle(connection, issued, now)
        else:
            held.append((agent, account, effective))
    reason = "account has no usage reading" if usage is None else decide(usage, live + held)
    if not reason:
        connection.execute(
            "INSERT INTO seat_reservations (request, agent, account, route, slot, reserved_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (request, key.agent, key.account, route, json.dumps(slot), now))
    return reason


def note_dispatch(connection, request, dispatch):
    connection.execute("UPDATE seat_reservations SET dispatch = ? WHERE request = ?", (dispatch, request))


def dispatched(connection, request, dispatch):
    return connection.execute("SELECT 1 FROM seat_reservations WHERE request = ? AND dispatch = ?",
                              (request, dispatch)).fetchone() is not None


def settle(connection, request, now):
    connection.execute(
        "UPDATE seat_reservations SET settled_at = ? WHERE request = ? AND settled_at IS NULL", (now, request),
    )


def serve(connection, databases):
    connection.execute("DELETE FROM served_projects")
    connection.executemany("INSERT INTO served_projects VALUES (?)",
                           [(database,) for database in sorted({str(Path(path).resolve()) for path in databases})])


def served(connection):
    return [row[0] for row in connection.execute("SELECT database FROM served_projects ORDER BY database")]


def prior_matches(database, candidates):
    if candidates:
        with closing(sqlite3.connect(Path(database).as_uri() + "?mode=ro", uri=True)) as project:
            return {(slot, dispatch) for slot, dispatch in candidates if project.execute(
                "SELECT 1 FROM prior_lease_seats WHERE (issue, role, dispatch) = (?, ?, ?)", (*slot[1:], dispatch)
            ).fetchone()}
    return set()


def refusal_kind(request):
    return f"worker_refusal:{request}"


def issued_request(request, refusal):
    count = (refusal or {}).get("count", 0)
    return f"{request}:retry:{count}" if count else request


def retire(connection, request, issued, key, now, *, read_check, write_check, dispatch=None, unissued=False):
    kind = refusal_kind(request)
    prior = read_check(connection, kind)["result"] or {}
    if issued_request(request, prior) != issued or (unissued and read_check(connection, key)["result"] is not None):
        return False
    create(connection)
    if dispatch is not None and not dispatched(connection, key, dispatch):
        return False
    settle(connection, key, now)
    write_check(connection, kind, {"checked_at": max(now, prior.get("checked_at", 0) + 1),
                                   "count": prior.get("count", 0) + 1})
    return True
