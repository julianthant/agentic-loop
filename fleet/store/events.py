import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from .database import connect
from .errors import StoreError

KINDS = ("started", "ended", "restarted", "rerouted", "handed_off", "switched_account", "moved", "released",
         "reviewer_started", "verdict_posted", "worker_exited")
RETENTION = 7 * 24 * 60 * 60
PAGE_LIMIT = 1000
TEXT_LIMIT = 200
FIELDS = ("id", "at", "repository", "issue", "role", "kind", "route", "account", "dispatch", "text")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, issue INTEGER NOT NULL, role TEXT NOT NULL,
        kind TEXT NOT NULL, route TEXT NOT NULL, account TEXT NOT NULL, dispatch TEXT NOT NULL, text TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS events_at ON events (at)",
)
WATCH = """INSERT OR IGNORE INTO worker_exits (dispatch, issue, role, terminal, host, account, route)
        VALUES (NEW.dispatch, NEW.issue, NEW.role, NEW.terminal, NEW.host, NEW.account, NEW.route)"""
LEASE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS worker_exits (
        dispatch TEXT PRIMARY KEY, issue INTEGER NOT NULL, role TEXT NOT NULL, terminal TEXT NOT NULL,
        host TEXT NOT NULL, account TEXT NOT NULL, route TEXT NOT NULL, exited_at REAL
    )""",
    """CREATE TABLE IF NOT EXISTS event_intents (
        dispatch TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, route TEXT,
        PRIMARY KEY (dispatch, kind)
    )""",
    f"""CREATE TRIGGER IF NOT EXISTS watch_opened_worker AFTER INSERT ON leases BEGIN {WATCH}; END""",
    f"""CREATE TRIGGER IF NOT EXISTS watch_new_worker AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN {WATCH}; DELETE FROM event_intents WHERE dispatch = OLD.dispatch; END""",
    """CREATE TRIGGER IF NOT EXISTS watch_replaced_worker AFTER UPDATE OF terminal, host ON leases
    WHEN OLD.dispatch = NEW.dispatch AND (OLD.terminal != NEW.terminal OR OLD.host != NEW.host)
    BEGIN
        UPDATE worker_exits SET terminal = NEW.terminal, host = NEW.host, account = NEW.account,
            route = NEW.route, exited_at = NULL WHERE dispatch = NEW.dispatch;
    END""",
    """CREATE TRIGGER IF NOT EXISTS forget_closed_worker_intents AFTER DELETE ON leases
    BEGIN DELETE FROM event_intents WHERE dispatch = OLD.dispatch; END""",
    """INSERT OR IGNORE INTO worker_exits (dispatch, issue, role, terminal, host, account, route)
    SELECT dispatch, issue, role, terminal, host, account, route FROM leases""",
    """UPDATE worker_exits AS watched SET terminal = lease.terminal, host = lease.host,
        account = lease.account, route = lease.route, exited_at = NULL
    FROM leases AS lease WHERE watched.dispatch = lease.dispatch
        AND (watched.terminal != lease.terminal OR watched.host != lease.host)""",
)
COLUMNS = "(at, issue, role, kind, route, account, dispatch, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
INSERT = f"INSERT INTO events {COLUMNS}"


def by_hand(kind, text=""):
    if text and text != "by hand" and not text.startswith("by hand: "):
        text = f"by hand: {text}"
    return kind, text[:TEXT_LIMIT] or "by hand"


def restart_log(log, reroute, previous, successor):
    manual = log == by_hand("restarted")
    if (manual or log == "restarted") and reroute and successor.tier == previous.tier \
            and reroute["route"] in (None, successor.route):
        return by_hand("rerouted", reroute["text"]) if manual else ("rerouted", reroute["text"])
    return log


def checked(log):
    kind, text = (log, "") if isinstance(log, str) else log
    if kind not in KINDS:
        raise ValueError(f"Unknown event kind {kind!r}")
    if not isinstance(text, str) or len(text) > TEXT_LIMIT or any(ord(char) < 32 for char in text):
        raise ValueError("Expected an event text of at most 200 printable characters")
    return kind, text


def write(connection, at, issue, role, session, log):
    kind, text = (log, "") if isinstance(log, str) else log
    kind, text = checked((kind, " ".join(text.split())[:TEXT_LIMIT]))
    connection.execute(INSERT,
                       (at, issue, role, kind, session.route, session.account, session.dispatch, text))


def reroute_intent(connection, dispatch):
    return connection.execute(
        "SELECT text, route FROM event_intents WHERE dispatch = ? AND kind = 'rerouted'", (dispatch,)).fetchone()


@contextmanager
def _project(database):
    if not Path(database).is_file():
        raise StoreError("Event log database is unavailable")
    try:
        with closing(connect(database)) as connection, connection:
            yield connection
    except sqlite3.Error as error:
        raise StoreError(f"Event log error: {error}") from error


def watched(database):
    with _project(database) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'worker_exits'").fetchone():
            return []
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(
            """SELECT dispatch, terminal, host FROM worker_exits WHERE exited_at IS NULL AND dispatch NOT IN (
                SELECT dispatch FROM parked_coders WHERE closed = 0
            ) ORDER BY rowid""")]


def confirm_exit(database, dispatch, at, *, terminal=None, host=None, text=""):
    with _project(database) as connection:
        row = connection.execute(
            "UPDATE worker_exits SET exited_at = ? WHERE dispatch = ? AND exited_at IS NULL "
            "AND terminal = coalesce(?, terminal) AND host = coalesce(?, host) "
            "RETURNING issue, role, route, account", (at, dispatch, terminal, host)).fetchone()
        if row is not None:
            issue, role, route, account = row
            connection.execute(INSERT, (at, issue, role, "worker_exited", route, account, dispatch, text))
    return row is not None


def forget_confirmed_exits(database):
    with _project(database) as connection:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'worker_exits'").fetchone():
            connection.execute("DELETE FROM worker_exits WHERE exited_at IS NOT NULL "
                               "AND dispatch NOT IN (SELECT dispatch FROM leases)")


class ProjectEvents:
    def __init__(self, database, repository):
        self.database = database
        self.repository = repository

    def _read(self, query, values):
        if not Path(self.database).is_file():
            return []
        try:
            with closing(connect(self.database)) as connection:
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
            with closing(connect(self.database)) as connection, connection:
                if connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'events'").fetchone():
                    connection.execute("DELETE FROM events WHERE at < ?", (now - RETENTION,))
        except sqlite3.Error as error:
            raise StoreError(f"Event log error: {error}") from error
