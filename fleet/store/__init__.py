import sqlite3
from contextlib import closing, contextmanager
from time import time

from .decisions import Decision as Decision, DecisionsStore as DecisionsStore

from .leases import (
    BACKSTOP_SCHEMA, CODER_ROUTES_SCHEMA, CREATE_LEASES, SPAWNED_SCHEMA, TEST_SLOTS_SCHEMA, ProjectStore,
    AccountAgentMismatch as AccountAgentMismatch,
    Lease as Lease,
    LeaseExists as LeaseExists,
    LeaseNotFound as LeaseNotFound,
    LeaseSession as LeaseSession,
    SessionMismatch as SessionMismatch,
    StoreError as StoreError,
    route_models as route_models,
)

SCHEMA_VERSION = 5


@contextmanager
def open_project(path, *, clock=time, accounts=None):
    try:
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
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
                elif version not in (2, 3, 4, SCHEMA_VERSION):
                    raise StoreError(f"Unsupported project database schema version {version}.")
                if version < 3:
                    for column in ("escalations INTEGER NOT NULL DEFAULT 0", "escalation_reason TEXT",
                                   "escalated_at REAL", "tier_started_at REAL"):
                        connection.execute(f"ALTER TABLE leases ADD COLUMN {column}")
                for statement in (*SPAWNED_SCHEMA, *TEST_SLOTS_SCHEMA, *BACKSTOP_SCHEMA, *CODER_ROUTES_SCHEMA):
                    connection.execute(statement)
                unconfirmed = connection.execute(
                    """SELECT issue, account, route FROM leases WHERE role = 'coder' AND account != ''
                       AND issue NOT IN (SELECT issue FROM confirmed_coder_routes)""").fetchall()
                if unconfirmed:
                    store = ProjectStore(connection, clock)
                    connection.executemany("INSERT INTO confirmed_coder_routes VALUES (?, ?)", [
                        (row["issue"], row["route"]) for row in unconfirmed
                        if not store._account_mismatch(row["account"], row["route"])])
                if version < 4:
                    connection.execute("INSERT OR IGNORE INTO coder_routes SELECT issue, route FROM leases WHERE role = 'coder'")
                if version < 5:
                    connection.execute("ALTER TABLE leases ADD COLUMN author_route TEXT")
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                connection.execute(
                    """INSERT OR IGNORE INTO coder_sessions
                       SELECT leases.issue, dispatch, confirmed.route, started_at
                       FROM leases JOIN confirmed_coder_routes AS confirmed ON confirmed.issue = leases.issue
                       WHERE role = 'coder' AND leases.issue NOT IN (SELECT issue FROM coder_sessions)""")
            yield ProjectStore(connection, clock, accounts=accounts)
    except sqlite3.Error as error:
        raise StoreError(f"Project database error: {error}") from error
