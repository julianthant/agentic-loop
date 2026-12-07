import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .errors import StoreError

KINDS = ("started", "ended", "restarted", "rerouted", "handed_off", "switched_account", "moved", "released",
         "reviewer_started", "verdict_posted", "worker_exited")
RETENTION = 7 * 24 * 60 * 60
PAGE_LIMIT = 1000
FIELDS = ("id", "at", "repository", "issue", "role", "kind", "route", "account", "dispatch", "text")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, issue INTEGER NOT NULL, role TEXT NOT NULL,
        kind TEXT NOT NULL, route TEXT NOT NULL, account TEXT NOT NULL, dispatch TEXT NOT NULL, text TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS events_at ON events (at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS events_exit ON events (dispatch) WHERE kind = 'worker_exited'",
)
WATCH = """INSERT OR IGNORE INTO exit_watch VALUES (OLD.dispatch, OLD.issue, OLD.role, OLD.terminal, OLD.host,
        OLD.account, OLD.route, CAST(strftime('%s', 'now') AS REAL))"""
LEASE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS exit_watch (
        dispatch TEXT PRIMARY KEY, issue INTEGER NOT NULL, role TEXT NOT NULL, terminal TEXT NOT NULL,
        host TEXT NOT NULL, account TEXT NOT NULL, route TEXT NOT NULL, since REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS move_requests (
        dispatch TEXT PRIMARY KEY, issue INTEGER NOT NULL, role TEXT NOT NULL, reason TEXT NOT NULL
    )""",
    f"""CREATE TRIGGER IF NOT EXISTS watch_replaced_worker AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN {WATCH}; DELETE FROM move_requests WHERE dispatch = OLD.dispatch; END""",
    f"""CREATE TRIGGER IF NOT EXISTS watch_closed_worker AFTER DELETE ON leases
    BEGIN {WATCH}; DELETE FROM move_requests WHERE dispatch = OLD.dispatch; END""",
)
COLUMNS = "(at, issue, role, kind, route, account, dispatch, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
INSERT = f"INSERT INTO events {COLUMNS}"
INSERT_EXIT = f"INSERT OR IGNORE INTO events {COLUMNS}"


def checked(log):
    kind, text = (log, "") if isinstance(log, str) else log
    if kind not in KINDS:
        raise ValueError(f"Unknown event kind {kind!r}")
    if not isinstance(text, str) or len(text) > 200 or any(ord(char) < 32 for char in text):
        raise ValueError("Expected an event text of at most 200 printable characters")
    return kind, text


def write(connection, at, issue, role, session, log):
    kind, text = (log, "") if isinstance(log, str) else log
    kind, text = checked((kind, " ".join(text.split())[:200]))
    connection.execute(INSERT_EXIT if kind == "worker_exited" else INSERT,
                       (at, issue, role, kind, session.route, session.account, session.dispatch, text))


def write_exit(database, at, issue, role, route, account, dispatch):
    with closing(sqlite3.connect(database)) as connection, connection:
        for statement in SCHEMA:
            connection.execute(statement)
        connection.execute(INSERT_EXIT, (at, issue, role, "worker_exited", route, account, dispatch, ""))


@contextmanager
def _project(database):
    try:
        with closing(sqlite3.connect(database)) as connection, connection:
            yield connection
    except sqlite3.Error as error:
        raise StoreError(f"Event log error: {error}") from error


def watched(database):
    names = ("dispatch", "issue", "role", "terminal", "host", "account", "route", "since")
    with _project(database) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'exit_watch'").fetchone():
            return []
        return [dict(zip(names, row)) for row in connection.execute(
            f"SELECT {', '.join(names)} FROM exit_watch ORDER BY since, dispatch")]


def confirm_exit(database, dispatch, at):
    with _project(database) as connection:
        row = connection.execute("DELETE FROM exit_watch WHERE dispatch = ? RETURNING issue, role, route, account",
                                 (dispatch,)).fetchone()
        if row is not None:
            issue, role, route, account = row
            connection.execute(INSERT_EXIT, (at, issue, role, "worker_exited", route, account, dispatch, ""))


def forget_watches(database, cutoff):
    with _project(database) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'exit_watch'").fetchone():
            connection.execute("DELETE FROM exit_watch WHERE since < ?", (cutoff,))


class ProjectEvents:
    def __init__(self, database, repository):
        self.database = database
        self.repository = repository

    def _read(self, query, values):
        if not Path(self.database).is_file():
            return []
        try:
            with closing(sqlite3.connect(self.database)) as connection:
                connection.row_factory = sqlite3.Row
                if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'events'").fetchone():
                    return []
                return [self._event(row) for row in connection.execute(query, values)]
        except sqlite3.Error as error:
            raise StoreError(f"Event log error: {error}") from error

    def _event(self, row):
        return {name: self.repository if name == "repository" else row[name] for name in FIELDS}

    def page(self, since=None, limit=100):
        columns = ", ".join(name for name in FIELDS if name != "repository")
        if since is None:
            return self._read(f"SELECT * FROM (SELECT {columns} FROM events ORDER BY id DESC LIMIT ?) ORDER BY id",
                              (limit,))
        return self._read(f"SELECT {columns} FROM events WHERE id > ? ORDER BY id LIMIT ?", (since, limit))

    def last_id(self):
        newest = self.page(None, 1)
        return newest[0]["id"] if newest else 0

    def prune(self, now):
        if not Path(self.database).is_file():
            return
        try:
            with closing(sqlite3.connect(self.database)) as connection, connection:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'events'").fetchone():
                    connection.execute("DELETE FROM events WHERE at < ?", (now - RETENTION,))
        except sqlite3.Error as error:
            raise StoreError(f"Event log error: {error}") from error
