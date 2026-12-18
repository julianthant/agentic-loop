import json
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .database import connect
from .seat_schema import HOSTLESS_LAUNCH as HOSTLESS_LAUNCH, LEASE_SEAT_SCHEMA as LEASE_SEAT_SCHEMA
from .ticket_capacity import full as tickets_full

BLOCKED_CLOSE = "blocked worker close unconfirmed"
CLOSE_REFUSED = "blocked worker close refused"
BLOCKED_SCAN = "ownership verification unavailable"
RETIRED = "worker start request was retired; retry the command"

RESERVATION_AGE = 15 * 60
CUSTODY = ("terminal", "host", "worktree", "pane", "execution_host")


def create(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS seat_reservations (
        request TEXT PRIMARY KEY, agent TEXT NOT NULL, account TEXT NOT NULL, route TEXT NOT NULL,
        slot TEXT, dispatch TEXT, reserved_at REAL NOT NULL, settled_at REAL)""")
    connection.execute("CREATE TABLE IF NOT EXISTS served_projects (database TEXT PRIMARY KEY)")
    connection.execute("CREATE TABLE IF NOT EXISTS exited_dispatches (dispatch TEXT PRIMARY KEY, exited_at REAL NOT NULL)")
    connection.execute("""CREATE TABLE IF NOT EXISTS worker_exits (
        dispatch TEXT NOT NULL, host TEXT NOT NULL, terminal TEXT NOT NULL, exited_at REAL NOT NULL,
        PRIMARY KEY (dispatch, host, terminal))""")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(seat_reservations)")}
    for column in (*CUSTODY, "replacement", "uncertain", "incumbent"):
        if column not in columns:
            connection.execute(f"ALTER TABLE seat_reservations ADD COLUMN {column} TEXT")


UNISSUED = """settled_at IS NULL AND dispatch IS NULL AND terminal IS NULL AND uncertain IS NULL
              AND replacement IS NULL AND reserved_at < ?"""


def expire_unissued(connection, now):
    connection.execute(f"""UPDATE seat_reservations SET settled_at = ? WHERE {UNISSUED}
        AND NOT EXISTS (SELECT 1 FROM fleet_checks WHERE kind = request AND result IS NOT NULL)""",
        (now, now - RESERVATION_AGE))


def stale_starts(connection, now):
    expire_unissued(connection, now)
    return [(key, json.loads(result)) for key, result in connection.execute(f"""
        SELECT request, result FROM seat_reservations JOIN fleet_checks ON kind = request
        WHERE {UNISSUED} AND request LIKE 'worker_start:%' AND result IS NOT NULL""", (now - RESERVATION_AGE,))]


def expire_start(connection, key, now):
    if connection.execute(f"UPDATE seat_reservations SET settled_at = ? WHERE request = ? AND {UNISSUED}",
                          (now, key, now - RESERVATION_AGE)).rowcount:
        connection.execute("DELETE FROM fleet_checks WHERE kind = ?", (key,))


def admit(connection, request, key, route, usage, *, occupancy, decide, now, slot=None, replacement=None, incumbent=None, ticket_limit=None):
    create(connection)
    databases = served(connection)
    if not databases:
        return "tracking has not registered any served projects"
    expire_unissued(connection, now)
    pending = [(request, agent, account, route, tuple(json.loads(slot or "null") or ()), dispatch)
               for request, agent, account, route, slot, dispatch in connection.execute(
                   "SELECT request, agent, account, route, slot, dispatch FROM seat_reservations "
                   "WHERE settled_at IS NULL")]
    gone = exits(connection)
    live, matched = occupancy(databases, {(slot, dispatch) for _, _, _, _, slot, dispatch in pending if slot and dispatch},
                              gone)
    held, slots = [], []
    for issued, agent, account, effective, target, dispatch in pending:
        if (target, dispatch) in matched or dispatch in gone:
            settle(connection, issued, now)
        else:
            held.append((agent, account, effective))
            slots.append(target)
    if slot and tickets_full(slot[0], slot[1], ticket_limit, slots):
        return "project ticket limit"
    reason = "account has no usage reading" if usage is None else decide(usage, live + held)
    if not reason:
        connection.execute("""DELETE FROM seat_reservations WHERE request = ? AND settled_at IS NOT NULL
                              AND dispatch IS NULL AND uncertain IS NULL AND replacement IS NULL""", (request,))
        connection.execute(
            "INSERT INTO seat_reservations (request, agent, account, route, slot, reserved_at, replacement, host, incumbent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (request, key.agent, key.account, route, json.dumps(slot), now, replacement, key.host if replacement else None, incumbent))
    return reason


def note_dispatch(connection, request, dispatch, **custody):
    fields = ", ".join(f"{name} = ?" for name in CUSTODY)
    connection.execute(f"UPDATE seat_reservations SET dispatch = ?, {fields} "
                       "WHERE request = ?", (dispatch, *(custody.get(name) for name in CUSTODY), request))


def exits(connection):
    return {row[0] for row in connection.execute("""
        SELECT dispatch FROM exited_dispatches EXCEPT
        SELECT dispatch FROM seat_reservations LEFT JOIN worker_exits USING (dispatch, host, terminal)
        WHERE dispatch IS NOT NULL AND exited_at IS NULL""")}


def record_exit(connection, dispatch, now, *, host=None, terminal=None):
    if host is None and terminal is None:
        known = custody(connection, dispatch)
        host, terminal = known.get("host"), known.get("terminal")
    connection.execute("INSERT OR IGNORE INTO exited_dispatches VALUES (?, ?)", (dispatch, now))
    if host and terminal:
        connection.execute("INSERT OR IGNORE INTO worker_exits VALUES (?, ?, ?, ?)", (dispatch, host, terminal, now))
    connection.execute("""UPDATE seat_reservations SET settled_at = ? WHERE dispatch = ? AND settled_at IS NULL
                          AND host IS ? AND terminal IS ?""", (now, dispatch, host, terminal))


def verified_exit(connection, dispatch, host, terminal):
    return connection.execute("SELECT 1 FROM worker_exits WHERE dispatch = ? AND host = ? AND terminal = ?",
                              (dispatch, host, terminal)).fetchone() is not None


def stop_evidence(connection, dispatch, host=None, terminal=None):
    row = connection.execute(
        f"""SELECT request, slot, dispatch, uncertain, replacement, {', '.join(CUSTODY)}, exited_at FROM seat_reservations
            LEFT JOIN worker_exits USING (dispatch, host, terminal)
            WHERE dispatch = ? AND (? IS NULL OR host = ?) AND (? IS NULL OR terminal = ?)
            ORDER BY uncertain IS NOT NULL DESC, reserved_at DESC, seat_reservations.rowid DESC LIMIT 1""",
        (dispatch, host, host, terminal, terminal)).fetchone()
    return dict(row) if row else {}


def unique_stop_evidence(connection, dispatch):
    identities = connection.execute(
        "SELECT DISTINCT host, terminal FROM seat_reservations WHERE dispatch = ? LIMIT 2", (dispatch,)).fetchall()
    return stop_evidence(connection, dispatch, *identities[0]) if len(identities) == 1 else {}


def handoff_worker(connection, database, state):
    identity = state.dispatch, state.host, state.terminal
    if worker := stop_evidence(connection, *identity):
        return worker
    slot = json.dumps((str(Path(database).resolve()), state.issue, "coder"))
    key = "handoff:" + uuid5(NAMESPACE_URL, json.dumps((slot, *identity))).hex
    route = state.coder_route or ""
    connection.execute("""INSERT OR IGNORE INTO seat_reservations
        (request, agent, account, route, slot, dispatch, host, terminal, reserved_at, settled_at)
        VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?)""",
        (key, route.split("/")[0], route, slot, *identity, state.updated_at, state.updated_at))
    return stop_evidence(connection, *identity)


def custody(connection, dispatch):
    known = stop_evidence(connection, dispatch)
    return {key: known[key] for key in CUSTODY} if known else {}


def lease_free_aliases(connection):
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'seat_reservations'"
    ).fetchone():
        return {}
    rows = connection.execute(
        "SELECT dispatch, terminal FROM seat_reservations WHERE dispatch IS NOT NULL AND slot = 'null'")
    return {name: dispatch for dispatch, terminal in rows
            for name in (dispatch, f"dispatch:{dispatch}", terminal) if name}


def standalone_routes(connection):
    from . import displaced_routes
    routes = defaultdict(list)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'seat_reservations'").fetchone():
        for agent, account, route in connection.execute(
            "SELECT agent, account, route FROM seat_reservations WHERE slot = 'null' AND settled_at IS NULL"
        ):
            routes[agent, account].append(route)
        for agent, account, route in displaced_routes(served(connection), exits(connection)):
            routes[agent, account].append(route)
    return {key: tuple(held) for key, held in routes.items()}


def unresolved(connection):
    return {row[0]: dict(zip(CUSTODY, row[1:])) for row in connection.execute(
        f"SELECT dispatch, {', '.join(CUSTODY)} FROM seat_reservations "
        "WHERE settled_at IS NULL AND dispatch IS NOT NULL")}


def replacement_worker(connection, request):
    row = connection.execute(
        f"""SELECT dispatch, {', '.join(CUSTODY)}, exited_at FROM seat_reservations
            LEFT JOIN worker_exits USING (dispatch, host, terminal) WHERE request = ? AND dispatch IS NOT NULL""",
        (request,)).fetchone()
    return dict(row) if row else None


def publication_matches(connection, database, issue, role, request, dispatch, terminal):
    return connection.execute("""
        SELECT 1 FROM seat_reservations WHERE request = ? AND dispatch = ? AND terminal = ?
        AND slot = ? AND settled_at IS NULL""",
        (request, dispatch, terminal, json.dumps((str(Path(database).resolve()), issue, role)))).fetchone() is not None


def dispatched(connection, request, dispatch):
    return connection.execute("SELECT 1 FROM seat_reservations WHERE request = ? AND dispatch = ?",
                              (request, dispatch)).fetchone() is not None


def settle(connection, request, now):
    connection.execute("UPDATE seat_reservations SET settled_at = ? WHERE request = ? AND settled_at IS NULL", (now, request))


def serve(connection, databases):
    connection.execute("DELETE FROM served_projects")
    connection.executemany("INSERT INTO served_projects VALUES (?)",
                           [(database,) for database in sorted({str(Path(path).resolve()) for path in databases})])


def served(connection):
    return [row[0] for row in connection.execute("SELECT database FROM served_projects ORDER BY database")]


UNLEASED_DISPLACED = """SELECT dispatch, terminal, host, account, route FROM displaced_seats
                        WHERE dispatch NOT IN (SELECT dispatch FROM leases)"""


def displaced(project):
    origins = project.execute(
        "SELECT dispatch, account, route FROM lease_seat_origins WHERE dispatch IN (SELECT dispatch FROM leases)"
    )
    return {dispatch: (account, route) for dispatch, account, route in origins}, project.execute(UNLEASED_DISPLACED).fetchall()


def prior_matches(database, candidates):
    if candidates:
        with closing(connect(database, read_only=True)) as project:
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


def predecessor(connection, database, lease, request, now, *, register_only=False):
    old = lease.session
    slot = json.dumps((str(Path(database).resolve()), lease.issue, lease.role))
    row = connection.execute("""SELECT request FROM seat_reservations WHERE slot = ? AND dispatch = ?
                                AND host = ? AND terminal = ? ORDER BY reserved_at DESC LIMIT 1""",
                             (slot, old.dispatch, old.host, old.terminal)).fetchone()
    if row and register_only:
        return row[0]
    if row:
        connection.execute("UPDATE seat_reservations SET replacement = COALESCE(replacement, ?) WHERE request = ?",
                           (request, row[0]))
        return row[0]
    key = "predecessor:" + request
    connection.execute("""INSERT OR IGNORE INTO seat_reservations
        (request, agent, account, route, slot, dispatch, reserved_at, settled_at, host, terminal, replacement)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (key, old.route.split("/")[0], old.account, old.route, slot, old.dispatch, now, now, old.host, old.terminal,
         None if register_only else request))
    return key


def replacements(connection, key=None):
    return [dict(row) for row in connection.execute("""
        SELECT request, replacement, slot, host, terminal, dispatch, exited_at, worktree, pane, execution_host, uncertain, incumbent
        FROM seat_reservations LEFT JOIN worker_exits USING (dispatch, host, terminal)
        WHERE replacement IS NOT NULL AND (dispatch IS NOT NULL OR settled_at IS NULL)
        AND (? IS NULL OR request = ?)""", (key, key))]


def uncertain_launches(connection, database):
    if not any(row[1] == "uncertain" for row in connection.execute("PRAGMA table_info(seat_reservations)")):
        return []
    return [dict(row) for row in connection.execute("""
        SELECT json_extract(slot, '$[1]') AS issue, json_extract(slot, '$[2]') AS role,
               replacement AS request, json_extract(result, '$.operation') AS operation,
               host, uncertain AS reason FROM seat_reservations LEFT JOIN fleet_checks ON kind = request
        WHERE uncertain IS NOT NULL AND json_extract(slot, '$[0]') = ?""", (str(Path(database).resolve()),))]


def blocked_scan(connection, blocked):
    if blocked:
        connection.execute("""UPDATE seat_reservations SET uncertain = ? WHERE replacement IS NOT NULL
                              AND uncertain IS NULL AND (dispatch IS NOT NULL OR settled_at IS NULL)""", (BLOCKED_SCAN,))
    else:
        connection.execute("UPDATE seat_reservations SET uncertain = NULL WHERE uncertain = ?", (BLOCKED_SCAN,))


def uncertain(connection, key):
    return connection.execute("SELECT 1 FROM seat_reservations WHERE request = ? AND uncertain IS NOT NULL",
                              (key,)).fetchone() is not None


def flag_replacement(connection, key, reason):
    return connection.execute(
        "UPDATE seat_reservations SET uncertain = ? WHERE request = ? AND replacement IS NOT NULL AND uncertain IS NULL",
        (reason, key)).rowcount == 1


def blocked_attempt(connection, key, dispatch, host, terminal, previous, reason):
    return connection.execute("""UPDATE seat_reservations SET uncertain = ?, replacement = COALESCE(replacement, request)
        WHERE request = ? AND dispatch IS ? AND host = ? AND terminal IS ? AND uncertain IS ?""",
        (reason, key, dispatch, host, terminal, previous)).rowcount == 1


def confirm_replacement(connection, key, dispatch, host, terminal, now):
    record_exit(connection, dispatch, now, host=host, terminal=terminal)
    return connection.execute("""UPDATE seat_reservations SET uncertain = NULL
        WHERE request = ? AND dispatch = ? AND host = ? AND terminal = ?""",
                              (key, dispatch, host, terminal)).rowcount == 1


def release_targets(connection, database, issue):
    return [tuple(row) for row in connection.execute("""
        SELECT request, reserved_at, replacement, dispatch, uncertain, host, terminal, slot, worktree, pane, execution_host
        FROM seat_reservations
        WHERE uncertain IS NOT NULL AND json_extract(slot, '$[0]') = ? AND json_extract(slot, '$[1]') = ?""",
        (str(Path(database).resolve()), issue))]


def captured_close(connection, targets, database, lease):
    session = lease.session
    for row in release_targets(connection, database, lease.issue):
        if row[4] not in ("worker close unconfirmed", BLOCKED_CLOSE):
            continue
        if (row[3], row[5], row[6], json.loads(row[7])[2]) != (session.dispatch, session.host, session.terminal, lease.role):
            continue
        if any(len(saved) in (5, 8, 11) and tuple(saved) == row[:len(saved)] for saved in targets):
            return True
    return False


def clear_uncertain(connection, targets, now):
    for target in targets:
        match = " AND host IS ? AND terminal IS ? AND slot IS ?" if len(target) >= 8 else ""
        if len(target) == 11:
            match += " AND worktree IS ? AND pane IS ? AND execution_host IS ?"
        connection.execute("""
            UPDATE seat_reservations SET replacement = NULL, uncertain = NULL, settled_at = COALESCE(settled_at, ?)
            WHERE request = ? AND reserved_at = ? AND replacement = ? AND dispatch IS ? AND uncertain = ?""" + match,
            (now, *target))


def finish_replacement(connection, request, dispatch):
    connection.execute("UPDATE seat_reservations SET replacement = NULL WHERE request = ? AND dispatch = ?",
                       (request, dispatch))


def withdraw_environment(connection, terminal, dispatch):
    connection.execute("""DELETE FROM fleet_checks WHERE kind = ?
                          AND json_extract(result, '$.values.FLEET_DISPATCH_ID') = ?""",
                       (f"worker_environment:{terminal}", dispatch))


def action_target(connection, dispatch, terminal, key=None):
    row = connection.execute("""
        SELECT request, slot, host, dispatch, terminal, uncertain, replacement, reserved_at FROM seat_reservations
        WHERE request = ? OR (? IS NULL AND dispatch = ? AND terminal = ?) ORDER BY uncertain IS NOT NULL DESC, reserved_at DESC LIMIT 1""",
        (key, key, dispatch, terminal)).fetchone()
    if row:
        return dict(row) | {"slot": json.loads(row["slot"] or "null")}


def hold_action(connection, key, reason):
    connection.execute("""UPDATE seat_reservations SET replacement = COALESCE(replacement, request),
                          uncertain = COALESCE(uncertain, ?) WHERE request = ? AND slot != 'null'""", (reason, key))


def begin_close(connection, target):
    return connection.execute("""UPDATE seat_reservations SET uncertain = 'worker close unconfirmed',
        replacement = COALESCE(replacement, request) WHERE request = :request AND reserved_at = :reserved_at
        AND dispatch IS :dispatch AND host IS :host AND terminal IS :terminal AND uncertain IS NULL
        AND replacement IS :replacement""", target).rowcount == 1


def finish_close(connection, target, reason=None):
    connection.execute("""UPDATE seat_reservations SET uncertain = :reason,
        replacement = CASE WHEN :reason IS NULL THEN :replacement ELSE replacement END
        WHERE request = :request AND reserved_at = :reserved_at AND dispatch IS :dispatch
        AND host IS :host AND terminal IS :terminal AND replacement = COALESCE(:replacement, request)
        AND uncertain = 'worker close unconfirmed'""", target | {"reason": reason})
