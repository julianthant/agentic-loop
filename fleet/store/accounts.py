"""SQLite account readings and quota holds shared by the checker and picker."""

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from time import time


@dataclass(frozen=True)
class AccountKey:
    host: str
    agent: str
    account: str


@dataclass(frozen=True)
class UsageWindow:
    name: str
    used_percent: float
    resets_at: float | None

    def exhausted(self, now):
        return self.used_percent >= 100 and (self.resets_at is None or now < self.resets_at)


@dataclass(frozen=True)
class UsageReading:
    observed_at: float
    windows: tuple[UsageWindow, ...]


@dataclass(frozen=True)
class AccountUsage:
    key: AccountKey
    available: bool
    reason: str | None
    windows: tuple[UsageWindow, ...]
    observed_at: float | None
    checked_at: float
    stale: bool
    quota_until: float | None


class AccountsStoreError(RuntimeError):
    pass


class AccountsStore:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _connect(self):
        try:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS accounts (
                        host TEXT NOT NULL,
                        agent TEXT NOT NULL,
                        account TEXT NOT NULL,
                        observed_at REAL,
                        windows TEXT NOT NULL DEFAULT '[]',
                        checked_at REAL NOT NULL,
                        stale INTEGER NOT NULL DEFAULT 1,
                        quota_until REAL,
                        PRIMARY KEY (host, agent, account)
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS account_check (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        checked_at REAL NOT NULL
                    )
                """)
                yield connection
        except sqlite3.Error as error:
            raise AccountsStoreError("Could not access the account store") from error

    def last_checked_at(self):
        with self._connect() as connection:
            return _last_checked_at(connection)

    def record_pass(self, readings, *, now):
        """Publish the configured roster and one reading or source failure per account."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            last = _last_checked_at(connection)
            if last is not None and now < last:
                return
            for row in connection.execute("SELECT host, agent, account FROM accounts").fetchall():
                if AccountKey(*row) not in readings:
                    connection.execute(
                        "DELETE FROM accounts WHERE (host, agent, account) = (?, ?, ?)", tuple(row)
                    )
            for key, reading in readings.items():
                _record_reading(connection, key, reading, now)
            connection.execute("INSERT OR REPLACE INTO account_check VALUES (1, ?)", (now,))

    def record_quota_hold(self, key, *, resets_at):
        """Extend a configured account's hold and report whether the account exists."""
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE accounts SET quota_until = MAX(COALESCE(quota_until, ?), ?)
                WHERE (host, agent, account) = (?, ?, ?)
                """,
                (resets_at, resets_at, *astuple(key)),
            )
            return updated.rowcount == 1

    def list_accounts(self, *, now=None):
        """Return configured accounts with availability evaluated at the supplied Unix time."""
        now = time() if now is None else now
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM accounts ORDER BY host, agent, account").fetchall()
        return [_account_usage(row, now) for row in rows]


def _last_checked_at(connection):
    row = connection.execute("SELECT checked_at FROM account_check WHERE singleton = 1").fetchone()
    return row[0] if row else None


def _record_reading(connection, key, reading, now):
    identity = astuple(key)
    connection.execute(
        """
        INSERT INTO accounts (host, agent, account, checked_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (host, agent, account) DO UPDATE SET checked_at = excluded.checked_at, stale = 1
        """,
        (*identity, now),
    )
    if reading is not None:
        connection.execute(
            """
            UPDATE accounts SET observed_at = ?, windows = ?, stale = 0
            WHERE (host, agent, account) = (?, ?, ?) AND (observed_at IS NULL OR observed_at <= ?)
            """,
            (
                reading.observed_at, json.dumps([astuple(window) for window in reading.windows]),
                *identity, reading.observed_at,
            ),
        )


def _account_usage(row, now):
    windows = tuple(UsageWindow(*window) for window in json.loads(row["windows"]))
    quota_until = row["quota_until"]
    reason = None
    if quota_until is not None and now < quota_until:
        reason = "quota hold"
    elif any(window.exhausted(now) for window in windows):
        reason = "quota exhausted"
    elif row["stale"]:
        reason = "usage source unavailable"
    return AccountUsage(
        AccountKey(row["host"], row["agent"], row["account"]), reason is None, reason, windows,
        row["observed_at"], row["checked_at"], bool(row["stale"]), quota_until,
    )
