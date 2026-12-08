import json
import sqlite3
from contextlib import closing

from .errors import StoreError

KEPT = 50
FIELDS = ("id", "sha", "started_at", "duration", "outcome", "reason", "red", "log")
SCHEMA = """CREATE TABLE IF NOT EXISTS full_suite_runs (
    id TEXT PRIMARY KEY, sha TEXT NOT NULL, started_at REAL NOT NULL, duration REAL NOT NULL,
    outcome TEXT NOT NULL, reason TEXT, red TEXT NOT NULL, log TEXT)"""


PENDING = """CREATE TABLE IF NOT EXISTS full_suite_pending (
    slot INTEGER PRIMARY KEY CHECK (slot = 1), id TEXT NOT NULL,
    sha TEXT NOT NULL, started_at REAL NOT NULL, deadline REAL NOT NULL)"""
PAGES = """CREATE TABLE IF NOT EXISTS full_suite_pages (
    id TEXT NOT NULL, page INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY (id, page))"""


def _pending(connection):
    row = connection.execute("SELECT id, sha, started_at, deadline FROM full_suite_pending").fetchone()
    return dict(row) if row else None


def _last_sha(connection):
    row = connection.execute("SELECT sha FROM full_suite_runs ORDER BY rowid DESC LIMIT 1").fetchone()
    return row["sha"] if row else None


def runner_state(path):
    with _database(path) as connection:
        connection.execute("BEGIN")
        return {"pending": _pending(connection), "last_sha": _last_sha(connection)}


def reserve_run(path, run):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if _pending(connection) is None and _last_sha(connection) != run["sha"]:
            connection.execute("INSERT INTO full_suite_pending VALUES (1, ?, ?, ?, ?)",
                               [run[key] for key in ("id", "sha", "started_at", "deadline")])
        return _pending(connection)


def record_page(path, ident, page, data):
    with _database(path) as connection:
        cursor = connection.execute(
            "INSERT INTO full_suite_pages SELECT id, ?, ? FROM full_suite_pending WHERE id = ? "
            "ON CONFLICT (id, page) DO UPDATE SET data = excluded.data", (page, data, ident))
        return bool(cursor.rowcount)


def record_run(path, run, *, pages=None, require_pending=False):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if require_pending:
            pending = _pending(connection)
            if pending is None or any(pending[key] != run[key] for key in ("id", "sha", "started_at")):
                recorded = connection.execute("SELECT 1 FROM full_suite_runs WHERE id = ?", (run["id"],)).fetchone()
                return [] if recorded else None
        if pages is not None:
            rows = connection.execute("SELECT page, data FROM full_suite_pages WHERE id = ? AND page <= ? ORDER BY page",
                                      (run["id"], pages)).fetchall()
            if len(rows) != pages or rows[0]["page"] != 1:
                raise ValueError("Run is missing red evidence pages")
            red = json.loads(b"".join(row["data"] for row in rows))
            if not valid_red(red):
                raise ValueError("Invalid red evidence")
            run = run | {"red": red}
        row = run | {"red": json.dumps(run["red"])}
        connection.execute(f"INSERT OR IGNORE INTO full_suite_runs ({', '.join(FIELDS)}) VALUES "
                           f"({', '.join('?' * len(FIELDS))})", [row[field] for field in FIELDS])
        connection.execute("DELETE FROM full_suite_pages WHERE id = ?", (run["id"],))
        connection.execute("DELETE FROM full_suite_pending WHERE id = ?", (run["id"],))
        old = connection.execute("SELECT id, log FROM full_suite_runs ORDER BY rowid DESC LIMIT -1 OFFSET ?",
                                 (KEPT,)).fetchall()
        connection.executemany("DELETE FROM full_suite_runs WHERE id = ?", [(row["id"],) for row in old])
    return [row["log"] for row in old if row["log"]]


def list_runs(path):
    with _database(path) as connection:
        rows = connection.execute("SELECT * FROM full_suite_runs ORDER BY rowid DESC").fetchall()
    return [dict(row) | {"red": json.loads(row["red"])} for row in rows]


def valid_red(red):
    return isinstance(red, list) and all(
        isinstance(row, dict) and row.keys() == {"path", "error"}
        and all(isinstance(value, str) for value in row.values()) for row in red)


class _database:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        try:
            self.connection = sqlite3.connect(self.path)
            self.connection.row_factory = sqlite3.Row
            with self.connection:
                for schema in (SCHEMA, PENDING, PAGES):
                    self.connection.execute(schema)
        except sqlite3.Error as error:
            raise StoreError(f"Project database error: {error}") from error
        return self.connection.__enter__()

    def __exit__(self, kind, error, trace):
        with closing(self.connection):
            self.connection.__exit__(kind, error, trace)
        if isinstance(error, sqlite3.Error):
            raise StoreError(f"Project database error: {error}") from error
