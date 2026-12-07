import sqlite3
from contextlib import closing
from pathlib import Path

from .errors import StoreError

KINDS = ("started", "ended", "restarted", "rerouted", "handed_off", "switched_account", "moved", "released",
         "reviewer_started", "verdict_posted", "worker_exited")
RETENTION = 7 * 24 * 60 * 60
PAGE_LIMIT = 1000
FIELDS = ("id", "at", "repository", "issue", "role", "kind", "route", "account", "dispatch", "text")

OUTBOX_SCHEMA = """CREATE TABLE IF NOT EXISTS event_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, issue INTEGER NOT NULL, role TEXT NOT NULL,
    kind TEXT NOT NULL, route TEXT NOT NULL, account TEXT NOT NULL, dispatch TEXT NOT NULL, text TEXT NOT NULL
)"""

LOG_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, repository TEXT NOT NULL, issue INTEGER NOT NULL,
        role TEXT NOT NULL, kind TEXT NOT NULL, route TEXT NOT NULL, account TEXT NOT NULL, dispatch TEXT NOT NULL,
        text TEXT NOT NULL, source TEXT NOT NULL, source_id INTEGER NOT NULL, UNIQUE (source, source_id, at)
    )""",
    "CREATE INDEX IF NOT EXISTS events_at ON events (at)",
)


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
    connection.execute(
        "INSERT INTO event_outbox (at, issue, role, kind, route, account, dispatch, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (at, issue, role, kind, session.route, session.account, session.dispatch, text))


def write_exit(database, at, issue, role, route, account, dispatch):
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute(OUTBOX_SCHEMA)
        connection.execute(
            "INSERT INTO event_outbox (at, issue, role, kind, route, account, dispatch, text) "
            "VALUES (?, ?, ?, 'worker_exited', ?, ?, ?, '')", (at, issue, role, route, account, dispatch))


class EventLog:
    def __init__(self, path):
        self.path = path

    def _connect(self):
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        for statement in LOG_SCHEMA:
            connection.execute(statement)
        return connection

    def drain(self, database, repository, now):
        if not Path(database).is_file():
            return []
        try:
            return self._drain(database, repository, now)
        except sqlite3.Error as error:
            raise StoreError(f"Event log error: {error}") from error

    def _drain(self, database, repository, now):
        source = str(Path(database).resolve())
        with closing(sqlite3.connect(database)) as project:
            project.row_factory = sqlite3.Row
            if not project.execute("SELECT 1 FROM sqlite_master WHERE name = 'event_outbox'").fetchone():
                return []
            rows = project.execute("SELECT * FROM event_outbox ORDER BY id").fetchall()
            if not rows:
                return []
            added = []
            with closing(self._connect()) as log, log:
                for row in rows:
                    cursor = log.execute(
                        "INSERT OR IGNORE INTO events (at, repository, issue, role, kind, route, account, dispatch, "
                        "text, source, source_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (row["at"], repository, row["issue"], row["role"], row["kind"], row["route"], row["account"],
                         row["dispatch"], row["text"], source, row["id"]))
                    if cursor.rowcount:
                        added.append(cursor.lastrowid)
                log.execute("DELETE FROM events WHERE at < ?", (now - RETENTION,))
                added = [event(found) for found in log.execute(
                    f"SELECT {', '.join(FIELDS)} FROM events WHERE id IN ({', '.join('?' * len(added))}) ORDER BY id",
                    added)] if added else []
            with project:
                project.execute("DELETE FROM event_outbox WHERE id <= ?", (rows[-1]["id"],))
        return added

    def page(self, since=None, limit=100):
        try:
            return self._page(since, limit)
        except sqlite3.Error as error:
            raise StoreError(f"Event log error: {error}") from error

    def _page(self, since, limit):
        with closing(self._connect()) as log:
            columns = ", ".join(FIELDS)
            if since is None:
                rows = log.execute(f"SELECT * FROM (SELECT {columns} FROM events ORDER BY id DESC LIMIT ?) ORDER BY id",
                                   (limit,))
            else:
                rows = log.execute(f"SELECT {columns} FROM events WHERE id > ? ORDER BY id LIMIT ?", (since, limit))
            return [event(row) for row in rows]


def event(row):
    return {name: row[name] for name in FIELDS}
