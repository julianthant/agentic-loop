import re
import sqlite3
from contextlib import closing, contextmanager
from math import isfinite
from pathlib import Path
from time import time

from .answer_prompts import migrate_wakes
from .authors import (
    AuthorMismatch as AuthorMismatch,
    coder_sessions as coder_sessions,
    create_authors,
    forget_coder_sessions as forget_coder_sessions,
    head_author as head_author,
    record_session_base as record_session_base,
    review_author as review_author,
    route_models as route_models,
    session_issues as session_issues,
    stage_reviewed_head as stage_reviewed_head,
    valid_route as valid_route,
    write_head_author as write_head_author,
)
from .ci_skips import CI_SKIPS_SCHEMA
from .custody import CUSTODY_SCHEMA, migrate_custody
from .database import connect
from .decisions import Decision as Decision, DecisionsStore as DecisionsStore
from .diagnoses import DIAGNOSES_SCHEMA
from .ladder import LADDER_SCHEMA
from .parked_waits import PARKED_WAITS_SCHEMA
from .events import LEASE_SCHEMA as EVENT_LEASE_SCHEMA, SCHEMA as EVENTS_SCHEMA
from .execution import create_execution
from .landing import SLOT_SCHEMA
from .outcomes import create_outcomes
from .owned import OWNED_SCHEMA, backfill_owned
from .questions import QUESTIONS_SCHEMA
from .releases import RELEASES_SCHEMA, migrate_releases
from .seats import LEASE_SEAT_SCHEMA, UNLEASED_DISPLACED, displaced, prior_matches
from .submissions import PUBLICATION_SCHEMA, guard_submissions
from .ticket_groups import create_groups
from .tickets import migrate_tickets

from .activity import MAX_COMPLETIONS, lease_activity as lease_activity, lease_occupied as lease_occupied
from .errors import StoreError as StoreError
from .leases import CREATE_LEASES, ProjectStore
from .lease_rows import (
    AccountAgentMismatch as AccountAgentMismatch,
    Lease as Lease,
    LeaseExists as LeaseExists,
    LeaseNotFound as LeaseNotFound,
    LeaseSession as LeaseSession,
    SessionMismatch as SessionMismatch,
)

SCHEMA_VERSION = 8

SPAWNED_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS spawned (
        issue INTEGER NOT NULL,
        dispatch TEXT NOT NULL,
        terminal TEXT NOT NULL,
        host TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (issue, dispatch)
    )""",
    """CREATE TRIGGER IF NOT EXISTS lease_handover AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN
        INSERT OR IGNORE INTO spawned (issue, dispatch, terminal, host, done)
        SELECT OLD.issue, OLD.dispatch, OLD.terminal, OLD.host, 1 WHERE OLD.role = 'coder';
        UPDATE spawned SET done = 1 WHERE issue = OLD.issue AND dispatch = OLD.dispatch;
    END""",
    """CREATE TRIGGER IF NOT EXISTS lease_release AFTER DELETE ON leases
    BEGIN
        UPDATE spawned SET done = 1 WHERE issue = OLD.issue AND dispatch = OLD.dispatch;
        DELETE FROM spawned WHERE issue = OLD.issue AND OLD.role = 'coder';
    END""",
)


BACKSTOP_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS backstop (
        issue INTEGER NOT NULL,
        tier TEXT NOT NULL,
        state TEXT NOT NULL,
        PRIMARY KEY (issue, tier)
    )""",
    """CREATE TRIGGER IF NOT EXISTS delete_coder_backstop AFTER DELETE ON leases
    WHEN OLD.role = 'coder'
    BEGIN
        DELETE FROM backstop WHERE issue = OLD.issue;
    END""",
)

CODER_ROUTES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS coder_routes (
        issue INTEGER NOT NULL, route TEXT NOT NULL, PRIMARY KEY (issue, route))""",
    """CREATE TRIGGER IF NOT EXISTS record_first_coder_route AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN INSERT OR IGNORE INTO coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS record_next_coder_route AFTER UPDATE OF route ON leases
    WHEN NEW.role = 'coder' AND NEW.route != OLD.route
    BEGIN INSERT OR IGNORE INTO coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TABLE IF NOT EXISTS confirmed_coder_routes (issue INTEGER PRIMARY KEY, route TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS confirm_first_coder_route AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN INSERT OR REPLACE INTO confirmed_coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS confirm_next_coder_route AFTER UPDATE OF dispatch, terminal ON leases
    WHEN NEW.role = 'coder' AND (NEW.dispatch != OLD.dispatch OR NEW.terminal != OLD.terminal)
    BEGIN INSERT OR REPLACE INTO confirmed_coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS release_confirmed_coder_route AFTER DELETE ON leases WHEN OLD.role = 'coder'
    BEGIN DELETE FROM confirmed_coder_routes WHERE issue = OLD.issue; END""",
)

def valid_model_id(model):
    return isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}", model) is not None


def validate_lease_event(event):
    if not isinstance(event, dict):
        raise ValueError("Expected a lifecycle event object")
    if event == {"kind": "nested-tool"}:
        return event
    model = event.get("model")
    if model is not None and not valid_model_id(model):
        raise ValueError("Expected a model identifier or null")
    session_id = event.get("session_id")
    if session_id is not None and (not isinstance(session_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", session_id)):
        raise ValueError("Expected a valid session identifier or null")
    if model is not None and not valid_model_id(session_id):
        raise ValueError("A model observation needs its session identifier")
    context = event.get("context_tokens")
    if "context_tokens" in event and ("model" not in event or not valid_model_id(session_id)
                                       or context is not None and (type(context) is not int or not 0 <= context < 2**31)):
        raise ValueError("Expected a session-bound context token count or null")
    kind = event.get("kind")
    if "completed" in event:
        completed = event["completed"]
        if (kind not in ("tool-start", "tool-end") or "context_tokens" not in event
                or not isinstance(completed, list) or not 0 < len(completed) <= MAX_COMPLETIONS
                or not all(isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key) for key in completed)):
            raise ValueError("Expected bounded session tool result digests")
    fields = event.keys() - {"model", "session_id", "context_tokens", "completed"}
    if kind in ("prompt", "stop") and fields == {"kind"}:
        return event
    ident = event.get("id")
    if isinstance(ident, str) and 0 < len(ident) <= 256 and "\x00" not in ident:
        if kind == "tool-end" and fields == {"kind", "id"}:
            return event
        if kind == "tool-start" and fields == {"kind", "id", "timeout"}:
            timeout = event["timeout"]
            if type(timeout) in (int, float) and 0 < timeout <= 2**31 and isfinite(timeout):
                return event
    raise ValueError("Expected a prompt, stop, or tool lifecycle event with a valid id and start timeout")


def read_seat_occupancy(occupant, now, configured, lifetime, databases, candidates, gone=frozenset()):
    if occupant is not None and occupant[0] not in databases:
        raise StoreError("tracking does not serve this worker's project")
    occupied, matched = [], set()
    for database, leases, origins, moved in served_seats(databases, configured):
        current = {((database, lease.issue, lease.role), lease.session.dispatch) for lease in leases}
        matched.update(candidates & current)
        matched.update(prior_matches(database, {item for item in candidates - current if item[0][0] == database}))
        for lease in leases:
            if lease.session.dispatch not in gone and lease_occupied(lease.harness, lease.updated_at, now, lifetime):
                account, route = origins.get(lease.session.dispatch, (lease.session.account, lease.session.route))
                occupied.append((route.split("/")[0], account, route))
        occupied.extend(_occupied_displaced(moved, gone))
    return occupied, matched


def _occupied_displaced(rows, gone):
    return [(route.split("/")[0], account, route) for dispatch, _, _, account, route in rows if dispatch not in gone]


def displaced_routes(databases, gone):
    for database in databases:
        try:
            with closing(connect(database, read_only=True)) as project:
                occupied = _occupied_displaced(project.execute(UNLEASED_DISPLACED), gone)
        except sqlite3.Error:
            continue
        yield from occupied


def displaced_workers(databases, configured, gone):
    moved, held, snapshots = {}, set(), {}
    for database, leases, _, rows in served_seats(databases, configured):
        snapshots[database] = rows
        held.update(lease.session.dispatch for lease in leases)
        moved.update({dispatch: {"terminal": terminal, "host": host}
                      for dispatch, terminal, host, _, _ in rows if dispatch not in gone})
    return {dispatch: known for dispatch, known in moved.items() if dispatch not in held}, held, snapshots


def prune_displaced(snapshots, gone):
    for database, rows in snapshots.items():
        retired = [tuple(row[:3]) for row in rows if row[0] in gone]
        if not retired or not Path(database).is_file():
            continue
        try:
            with closing(connect(database)) as project, project:
                project.executemany("""INSERT OR IGNORE INTO question_seats (issue, role, dispatch, terminal)
                                       SELECT issue, role, dispatch, terminal
                                       FROM prior_lease_seats JOIN displaced_seats USING (dispatch)
                                       WHERE dispatch = ? AND terminal = ? AND host = ?""", retired)
                project.executemany("""DELETE FROM displaced_seats WHERE dispatch = ? AND terminal = ? AND host = ?
                                       AND dispatch NOT IN (SELECT dispatch FROM leases)""", retired)
        except sqlite3.Error:
            continue


def served_seats(databases, configured):
    for database in databases:
        if not Path(database).is_file():
            raise StoreError("a served project's lease database is unavailable")
        try:
            leases, origins, moved = _seat_snapshot(database, configured)
        except (StoreError, sqlite3.Error) as error:
            raise StoreError("a served project's lease database is unreadable") from error
        yield database, leases, origins, moved


def _seat_snapshot(database, configured):
    with closing(connect(database, read_only=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        if (connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
                and connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"):
            try:
                project = ProjectStore(connection, time, accounts=configured)
                return project.list_leases(), *displaced(connection)
            except sqlite3.OperationalError as error:
                if not str(error).startswith(("no such table:", "no such column:")):
                    raise
    with open_project(database, accounts=configured) as project:
        return project.list_leases(), *displaced(project._connection)


_initialized = {}


def _project_file(path):
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _ready(connection, identity):
    if identity is None or identity not in _initialized:
        return False
    if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        return False
    if connection.execute("PRAGMA schema_version").fetchone()[0] != _initialized[identity]:
        return False
    return connection.execute(
        """SELECT 1 FROM leases WHERE role = 'coder' AND account != ''
           AND issue NOT IN (SELECT issue FROM confirmed_coder_routes) LIMIT 1"""
    ).fetchone() is None


@contextmanager
def open_project(path, *, clock=time, accounts=None):
    try:
        with closing(connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            store = ProjectStore(connection, clock, accounts=accounts)
            identity = _project_file(path)
            if _ready(connection, identity):
                guard_submissions(connection, path)
                yield store
                return
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    connection.execute(CREATE_LEASES)
                elif version == 1:
                    connection.execute("ALTER TABLE leases RENAME TO leases_v1")
                    connection.execute(CREATE_LEASES)
                    connection.execute("INSERT INTO leases SELECT * FROM leases_v1")
                    connection.execute("DROP TABLE leases_v1")
                elif version not in (2, 3, 4, 5, 6, 7, SCHEMA_VERSION):
                    raise StoreError(f"Unsupported project database schema version {version}.")
                if version < 3:
                    for column in ("escalations INTEGER NOT NULL DEFAULT 0", "escalation_reason TEXT",
                                   "escalated_at REAL", "tier_started_at REAL"):
                        connection.execute(f"ALTER TABLE leases ADD COLUMN {column}")
                have_owned = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'owned'").fetchone()
                for statement in (*SPAWNED_SCHEMA, *BACKSTOP_SCHEMA, *CODER_ROUTES_SCHEMA,
                                  *QUESTIONS_SCHEMA, *LEASE_SEAT_SCHEMA, *EVENTS_SCHEMA, *EVENT_LEASE_SCHEMA,
                                  *RELEASES_SCHEMA, *OWNED_SCHEMA, *CUSTODY_SCHEMA,
                                  *DIAGNOSES_SCHEMA, *PUBLICATION_SCHEMA, *CI_SKIPS_SCHEMA, *LADDER_SCHEMA,
                                  *PARKED_WAITS_SCHEMA):
                    connection.execute(statement)
                migrate_custody(connection)
                unconfirmed = connection.execute(
                    """SELECT issue, account, route FROM leases WHERE role = 'coder' AND account != ''
                       AND issue NOT IN (SELECT issue FROM confirmed_coder_routes)""").fetchall()
                if unconfirmed:
                    connection.executemany("INSERT INTO confirmed_coder_routes VALUES (?, ?)", [
                        (row["issue"], row["route"]) for row in unconfirmed
                        if not store._account_mismatch(row["account"], row["route"])])
                if version < 4:
                    connection.execute("INSERT OR IGNORE INTO coder_routes SELECT issue, route FROM leases WHERE role = 'coder'")
                create_authors(connection)
                migrate_tickets(connection)
                create_groups(connection)
                create_execution(connection)
                for statement in SLOT_SCHEMA:
                    connection.execute(statement)
                if "held_at" not in {row["name"] for row in connection.execute("PRAGMA table_info(landing_slot)")}:
                    connection.execute("ALTER TABLE landing_slot ADD COLUMN held_at REAL")
                    connection.execute("UPDATE landing_slot SET held_at = ? WHERE held = 1", (clock(),))
                create_outcomes(connection)
                migrate_releases(connection)
                if not have_owned:
                    backfill_owned(connection)
                if version < 5:
                    if "harness" not in {row["name"] for row in connection.execute("PRAGMA table_info(leases)")}:
                        connection.execute("ALTER TABLE leases ADD COLUMN harness TEXT")
                if version < 6 and "same_model_fallback" not in {
                        row["name"] for row in connection.execute("PRAGMA table_info(leases)")}:
                    connection.execute("ALTER TABLE leases ADD COLUMN same_model_fallback INTEGER NOT NULL DEFAULT 0")
                if version < SCHEMA_VERSION:
                    migrate_wakes(connection)
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                schema = connection.execute("PRAGMA schema_version").fetchone()[0]
            if identity is not None:
                _initialized[identity] = schema
            guard_submissions(connection, path)
            yield store
    except sqlite3.Error as error:
        raise StoreError(f"Project database error: {error}") from error
