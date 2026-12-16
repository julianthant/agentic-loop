"""Worker submission and restart publication."""

import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .authors import record_session_base
from .lease_rows import SessionMismatch


PUBLICATION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS restart_publications (
        host TEXT NOT NULL, terminal TEXT NOT NULL, dispatch TEXT NOT NULL, environment TEXT NOT NULL, run TEXT,
        PRIMARY KEY (host, terminal, dispatch))""",
    """CREATE TRIGGER IF NOT EXISTS discard_restart_publication AFTER DELETE ON leases
       BEGIN DELETE FROM restart_publications WHERE (host, terminal, dispatch) = (OLD.host, OLD.terminal, OLD.dispatch); END""",
    """CREATE TRIGGER IF NOT EXISTS supersede_restart_publication AFTER UPDATE OF host, terminal, dispatch ON leases
       WHEN (OLD.host, OLD.terminal, OLD.dispatch) != (NEW.host, NEW.terminal, NEW.dispatch)
       BEGIN DELETE FROM restart_publications WHERE (host, terminal, dispatch) = (OLD.host, OLD.terminal, OLD.dispatch); END""",
)


def stage_publication(store, lease, session, values, run, base):
    if lease.role == "coder" and not record_session_base(store, lease.issue, session.dispatch, base):
        raise SessionMismatch("could not record the replacement coder's starting commit")
    store._connection.execute("INSERT INTO restart_publications VALUES (?, ?, ?, ?, ?)",
                              (*session.worker_identity, json.dumps(values), run))


def pending_workers(store):
    return {tuple(row) for row in store._connection.execute("SELECT host, terminal, dispatch FROM restart_publications")}


def pending_publication(store, session):
    row = store._connection.execute(
        "SELECT environment, run FROM restart_publications WHERE (host, terminal, dispatch) = (?, ?, ?)",
        session.worker_identity).fetchone()
    return (json.loads(row[0]), row[1]) if row else None


def published(store, session):
    with store._transaction():
        store._connection.execute("DELETE FROM restart_publications WHERE (host, terminal, dispatch) = (?, ?, ?)",
                                  session.worker_identity)


def submission_lock(database, dispatch):
    from fleet.orca.custody import host_lock

    identity = uuid5(NAMESPACE_URL, f"{Path(database).resolve()}:{dispatch}")
    return host_lock(f"submission-{identity}", blocking=False)


@contextmanager
def cleanup_lock(database, dispatch, host, terminal):
    from fleet.orca.custody import host_lock

    with ExitStack() as locks:
        for key in (("dispatch", dispatch), ("terminal", terminal)):
            if not key[1]:
                continue
            identity = uuid5(NAMESPACE_URL, f"{Path(database).resolve()}:{key!r}")
            locks.enter_context(host_lock(f"cleanup-{identity}", blocking=False))
        yield


def guard_submissions(connection, database):
    def submitting(dispatch):
        try:
            with submission_lock(database, dispatch):
                return False
        except BlockingIOError:
            return True

    def cleaning(dispatch, host, terminal):
        try:
            with cleanup_lock(database, dispatch, host, terminal):
                return False
        except BlockingIOError:
            return True

    connection.create_function("cleaning", 3, cleaning)
    for name, event in (("insert", "INSERT"), ("update", "UPDATE OF dispatch, host, terminal")):
        connection.execute(f"""CREATE TEMP TRIGGER protect_cleanup_{name} BEFORE {event} ON main.leases
                               WHEN cleaning(NEW.dispatch, NEW.host, NEW.terminal)
                               BEGIN SELECT RAISE(ABORT, 'worker cleanup in progress'); END""")
    connection.create_function("submitting", 1, submitting)
    connection.execute("""CREATE TEMP TRIGGER protect_submission BEFORE DELETE ON main.question_replacements
                          WHEN submitting(OLD.dispatch)
                          BEGIN SELECT RAISE(ABORT, 'replacement submission in progress'); END""")


def launch_owned(store, dispatch, request, host, terminal, *, incumbent=None):
    issue, role = None, None
    if incumbent:
        issue, role = incumbent.issue, incumbent.role
        current = store._session(issue, role)
        if (not current or current.worker_identity != (host, terminal, dispatch)
                or store.replacement_request(dispatch) != request):
            return True
    return store._connection.execute("""
        SELECT 1 FROM leases WHERE (dispatch = :dispatch OR (host, terminal) = (:host, :terminal))
            AND (:issue IS NULL OR (issue, role) != (:issue, :role))
        UNION ALL SELECT 1 FROM parked_coders
            WHERE closed = 0 AND (dispatch = :dispatch OR (host, terminal) = (:host, :terminal))
        UNION ALL SELECT 1 FROM question_replacements WHERE (dispatch = :dispatch OR request = :request)
            AND (:issue IS NULL OR dispatch != :dispatch)
        UNION ALL SELECT 1 FROM custody WHERE dispatch = :dispatch AND state != 'released'
            AND NOT (issue IS :issue AND :role IS 'coder' AND EXISTS (
                SELECT 1 FROM custody_handoffs WHERE (dispatch, host, terminal) = (:dispatch, :host, :terminal)))
        LIMIT 1""", dict(dispatch=dispatch, request=request, host=host, terminal=terminal, issue=issue, role=role)).fetchone() is not None


def competing_claim(store, dispatch, host, terminal, owner):
    issue, role = owner or (None, None)
    db = store._connection
    rows = db.execute("""
        SELECT issue, role, dispatch, host, terminal FROM leases
        UNION ALL SELECT issue, 'coder', dispatch, host, terminal FROM parked_coders WHERE closed = 0""")
    authorized = False
    for number, kind, current, location, handle in rows:
        if current != dispatch and (terminal != handle or host and location != host):
            continue
        if (number, kind, current, handle) != (issue, role, dispatch, terminal) or host and location != host:
            return True
        authorized = True
    return db.execute("""
        SELECT 1 FROM question_replacements WHERE dispatch = ? AND NOT ?
        UNION ALL SELECT 1 FROM custody WHERE dispatch = ? AND state != 'released'
            AND NOT (? AND issue = ? AND ? = 'coder')""",
        (dispatch, authorized, dispatch, authorized, issue, role)).fetchone() is not None
