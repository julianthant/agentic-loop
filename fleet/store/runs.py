import json
import sqlite3
from contextlib import closing

from .errors import StoreError

KEPT = 50
FIELDS = ("id", "sha", "started_at", "duration", "outcome", "reason", "red", "log")
SCHEMA = """CREATE TABLE IF NOT EXISTS full_suite_runs (
    id TEXT PRIMARY KEY, sha TEXT NOT NULL, started_at REAL NOT NULL, duration REAL NOT NULL,
    outcome TEXT NOT NULL, reason TEXT, red TEXT NOT NULL, log TEXT)"""


def record_run(path, run):
    row = run | {"red": json.dumps(run["red"])}
    with _database(path) as connection:
        connection.execute(f"INSERT OR IGNORE INTO full_suite_runs ({', '.join(FIELDS)}) VALUES "
                           f"({', '.join('?' * len(FIELDS))})", [row[field] for field in FIELDS])
        old = connection.execute("SELECT id, log FROM full_suite_runs ORDER BY rowid DESC LIMIT -1 OFFSET ?",
                                 (KEPT,)).fetchall()
        connection.executemany("DELETE FROM full_suite_runs WHERE id = ?", [(row["id"],) for row in old])
    return [row["log"] for row in old if row["log"]]


def list_runs(path):
    with _database(path) as connection:
        rows = connection.execute("SELECT * FROM full_suite_runs ORDER BY rowid DESC").fetchall()
    return [dict(row) | {"red": json.loads(row["red"])} for row in rows]


class _database:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        try:
            self.connection = sqlite3.connect(self.path)
            self.connection.row_factory = sqlite3.Row
            with self.connection:
                self.connection.execute(SCHEMA)
        except sqlite3.Error as error:
            raise StoreError(f"Project database error: {error}") from error
        return self.connection.__enter__()

    def __exit__(self, kind, error, trace):
        with closing(self.connection):
            self.connection.__exit__(kind, error, trace)
        if isinstance(error, sqlite3.Error):
            raise StoreError(f"Project database error: {error}") from error
