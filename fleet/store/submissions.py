"""Worker submission and restart publication."""

import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5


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


def guard_submissions(connection, database):
    def submitting(dispatch):
        try:
            with submission_lock(database, dispatch):
                return False
        except BlockingIOError:
            return True

    connection.create_function("submitting", 1, submitting)
    connection.execute("""CREATE TEMP TRIGGER protect_submission BEFORE DELETE ON main.question_replacements
                          WHEN submitting(OLD.dispatch)
                          BEGIN SELECT RAISE(ABORT, 'replacement submission in progress'); END""")


def launch_owned(store, dispatch, request, host, terminal):
    return store._connection.execute("""
        SELECT 1 FROM leases WHERE dispatch = :dispatch OR (host, terminal) = (:host, :terminal)
        UNION ALL SELECT 1 FROM parked_coders
            WHERE closed = 0 AND (dispatch = :dispatch OR (host, terminal) = (:host, :terminal))
        UNION ALL SELECT 1 FROM question_replacements WHERE dispatch = :dispatch OR request = :request
        UNION ALL SELECT 1 FROM custody WHERE dispatch = :dispatch
        LIMIT 1""", dict(dispatch=dispatch, request=request, host=host, terminal=terminal)).fetchone() is not None
