import sqlite3
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from time import time


SCHEMA_VERSION = 2
CREATE_LEASES = """
CREATE TABLE leases (
    issue INTEGER NOT NULL CHECK (issue > 0),
    role TEXT NOT NULL CHECK (role IN ('coder', 'reviewer', 'advisor')),
    repository TEXT NOT NULL,
    stage TEXT NOT NULL,
    "commit" TEXT,
    dispatch TEXT NOT NULL CHECK (length(dispatch) > 0),
    terminal TEXT NOT NULL CHECK (length(terminal) > 0),
    host TEXT NOT NULL,
    account TEXT NOT NULL,
    route TEXT NOT NULL,
    tier TEXT NOT NULL,
    restarts INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    prompted_at REAL,
    PRIMARY KEY (issue, role)
)
"""


class StoreError(RuntimeError):
    pass


class LeaseExists(StoreError):
    pass


class LeaseNotFound(StoreError):
    pass


class SessionMismatch(StoreError):
    pass


@dataclass(frozen=True)
class LeaseSession:
    dispatch: str
    terminal: str
    host: str
    account: str
    route: str
    tier: str


@dataclass(frozen=True)
class Lease:
    issue: int
    role: str
    repository: str
    stage: str
    commit: str | None
    session: LeaseSession
    restarts: int
    started_at: float
    updated_at: float
    prompted_at: float | None
    age_seconds: float


@contextmanager
def open_project(path, *, clock=time):
    """Open the project store at path with a clock that returns Unix seconds."""
    try:
        with closing(sqlite3.connect(path)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    connection.execute(CREATE_LEASES)
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif version == 1:
                    # Version 2 adds the advisor role; SQLite cannot alter a CHECK, so the table is rebuilt.
                    connection.execute("ALTER TABLE leases RENAME TO leases_v1")
                    connection.execute(CREATE_LEASES)
                    connection.execute("INSERT INTO leases SELECT * FROM leases_v1")
                    connection.execute("DROP TABLE leases_v1")
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise StoreError(f"Unsupported project database schema version {version}.")
            yield ProjectStore(connection, clock)
    except sqlite3.Error as error:
        raise StoreError(f"Project database error: {error}") from error


class ProjectStore:
    def __init__(self, connection, clock):
        self._connection = connection
        self._clock = clock

    @contextmanager
    def owned_lease(self, issue, role, *, dispatch, terminal):
        """Require the current session in the same transaction as its write."""
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                'SELECT dispatch, terminal, "commit" FROM leases WHERE issue = ? AND role = ?', (issue, role)
            ).fetchone()
            if row is None:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            if (row["dispatch"], row["terminal"]) != (dispatch, terminal):
                raise SessionMismatch(f"Current session does not own the lease for issue {issue} ({role}).")
            yield row["commit"]

    def open_lease(self, issue, role, *, repository, stage, session, commit=None):
        now = self._clock()
        with self._connection:
            result = self._connection.execute(
                """
                INSERT INTO leases (
                    issue, role, repository, stage, "commit", dispatch, terminal,
                    host, account, route, tier, started_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue, role) DO NOTHING
                """,
                (issue, role, repository, stage, commit, *astuple(session), now, now),
            )
            if not result.rowcount:
                raise LeaseExists(f"Lease already exists for issue {issue} ({role}).")

    def update_lease(self, issue, role, *, dispatch, terminal):
        with self._connection:
            result = self._connection.execute(
                """
                UPDATE leases SET updated_at = ?, prompted_at = NULL
                WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
                """,
                (self._clock(), issue, role, dispatch, terminal),
            )
            if result.rowcount:
                return
            if not self._connection.execute(
                "SELECT 1 FROM leases WHERE issue = ? AND role = ?", (issue, role)
            ).fetchone():
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            raise SessionMismatch(f"Current session does not own the lease for issue {issue} ({role}).")

    def mark_prompted(self, issue, role):
        self._change(issue, role, "prompted_at = COALESCE(prompted_at, ?)", (self._clock(),))

    def replace_session(self, issue, role, session):
        self._change(
            issue, role, "dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?",
            astuple(session),
        )

    def set_stage(self, issue, role, stage, commit):
        self._change(issue, role, 'stage = ?, "commit" = ?', (stage, commit))

    def raise_restarts(self, issue, role, *, previously):
        """Advance the observed restart count once, even if the caller retries."""
        self._change(
            issue, role, "restarts = CASE WHEN restarts = ? THEN restarts + 1 ELSE restarts END",
            (previously,),
        )

    def delete_lease(self, issue, role):
        with self._connection:
            self._connection.execute("DELETE FROM leases WHERE issue = ? AND role = ?", (issue, role))

    def list_leases(self):
        rows = self._connection.execute("SELECT * FROM leases ORDER BY issue, role").fetchall()
        now = self._clock()
        return [_lease(row, now) for row in rows]

    def _change(self, issue, role, assignment, values):
        with self._connection:
            result = self._connection.execute(
                f"UPDATE leases SET {assignment} WHERE issue = ? AND role = ?", (*values, issue, role)
            )
            if not result.rowcount:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")


def _lease(row, now):
    fields = dict(row)
    session = LeaseSession(**{
        name: fields.pop(name) for name in ("dispatch", "terminal", "host", "account", "route", "tier")
    })
    return Lease(**fields, session=session, age_seconds=max(0, now - fields["updated_at"]))
