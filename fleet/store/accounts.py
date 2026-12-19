import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass, field, replace
from math import inf
from time import gmtime, strftime, time

from fleet.store import seats, unserved
from fleet.store.account_idle import confirm_idle
from fleet.store.database import connect

USAGE_MAX_AGE = 15 * 60
READ_FAILING_AGE = 10 * 60
HOST_TIMEOUT = "host probe timed out"
SIGN_IN_REQUIRED = "sign-in required"
UNREACHABLE = "unreachable"
BLOCKED_AT_PROMPT = "blocked at startup prompt"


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
    idle: bool = False


@dataclass(frozen=True)
class UsageFailure:
    kind: str
    observed_at: float | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Unreachable:
    observed_at: float
    kind: str = field(default=UNREACHABLE, compare=False)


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
    confirmed_at: float | None = None
    failure: str | None = None
    unreachable_kind: str | None = None
    standalone_routes: tuple[str, ...] = ()
    unserved_models: tuple[str, ...] = ()

    def fresh_at(self, now, windows=None):
        if self.confirmed_at is not None and self._open(now, windows):
            return self.confirmed_at
        return self.observed_at

    def current(self, now, windows=None):
        if self.stale or (self.confirmed_at is not None and not self._open(now, windows)):
            return False
        fresh_at = self.fresh_at(now, windows)
        return fresh_at is not None and now - fresh_at <= USAGE_MAX_AGE

    def _open(self, now, windows):
        return any(window.resets_at is not None and now < window.resets_at for window in windows or self.windows)


_ADDED_COLUMNS = {
    "quota_held_at": "REAL", "sign_in_held_at": "REAL", "unreachable_at": "REAL", "confirmed_at": "REAL", "failure": "TEXT",
    "unreachable_kind": "TEXT", "failure_at": "REAL", "evidence_at": "REAL", "blocked_until": "REAL",
}


class AccountsStoreError(RuntimeError):
    pass


class AccountsStore:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _connect(self):
        try:
            with closing(connect(self.path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS accounts (
                        host TEXT NOT NULL, agent TEXT NOT NULL, account TEXT NOT NULL, observed_at REAL,
                        windows TEXT NOT NULL DEFAULT '[]', checked_at REAL NOT NULL, stale INTEGER NOT NULL DEFAULT 1,
                        quota_until REAL, quota_held_at REAL, sign_in_held_at REAL, unreachable_at REAL,
                        confirmed_at REAL, failure TEXT, unreachable_kind TEXT, failure_at REAL, evidence_at REAL,
                        blocked_until REAL, PRIMARY KEY (host, agent, account)
                    )
                """)
                if additions := _ADDED_COLUMNS.keys() - _columns(connection):
                    connection.execute("BEGIN IMMEDIATE")
                    for column in sorted(additions - _columns(connection)):
                        connection.execute(f"ALTER TABLE accounts ADD COLUMN {column} {_ADDED_COLUMNS[column]}")
                    connection.commit()
                connection.execute("""CREATE TABLE IF NOT EXISTS account_check (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1), checked_at REAL NOT NULL)""")
                yield connection
        except sqlite3.Error as error:
            raise AccountsStoreError("Could not access the account store") from error

    @contextmanager
    def _check_state(self, *, write=False):
        with self._connect() as connection:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            _create_checks(connection)
            yield connection

    def check_state(self, kind):
        with self._check_state() as connection:
            return self._check_row(connection, kind)

    def uncertain_launches(self, database):
        with self._check_state() as connection:
            return seats.uncertain_launches(connection, database)

    def read_worker_environment(self, terminal):
        try:
            with closing(connect(self.path, read_only=True)) as connection:
                key = f"worker_environment:{terminal}"
                table = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'fleet_checks'").fetchone()
                row = connection.execute("SELECT result FROM fleet_checks WHERE kind = ?", (key,)).fetchone() if table else None
                return json.loads(row[0]) if row and row[0] else None
        except sqlite3.Error as error:
            raise AccountsStoreError("Could not read the worker's Fleet lease environment") from error

    def request_check(self, kind, *, follow_up=False):
        with self._check_state(write=True) as connection:
            connection.execute("""
                INSERT INTO fleet_checks (kind, requested) VALUES (?, 1)
                ON CONFLICT (kind) DO UPDATE SET requested = requested + (? OR requested = completed)
            """, (kind, follow_up))
            return self._check_row(connection, kind)

    def record_check(self, kind, result):
        with self._check_state(write=True) as connection:
            current = self._check_row(connection, kind)
            request_id = result.get("request_id") or 0
            if request_id > current["request_id"]:
                raise ValueError("Unknown force-check request")
            _write_check(connection, kind, result, request_id)
            return self._check_row(connection, kind)

    @staticmethod
    def _check_row(connection, kind):
        row = connection.execute("SELECT requested, completed, result FROM fleet_checks WHERE kind = ?", (kind,)).fetchone()
        if row is None:
            return {"request_id": 0, "pending": False, "result": None}
        return {"request_id": row["requested"], "pending": row["requested"] > row["completed"],
                "result": json.loads(row["result"]) if row["result"] is not None else None}

    def last_checked_at(self):
        with self._connect() as connection:
            return _last_checked_at(connection)

    def record_pass(self, readings, *, now, roster=None, backoffs=()):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = (last := _last_checked_at(connection)) is None or now >= last
            roster = set(readings if roster is None else roster)
            present = {AccountKey(*tuple(row)) for row in connection.execute("SELECT host, agent, account FROM accounts")}
            for key in present - roster if current else ():
                connection.execute("DELETE FROM accounts WHERE (host, agent, account) = (?, ?, ?)", astuple(key))
            for key in roster - set(readings) if current else ():
                connection.execute("INSERT OR IGNORE INTO accounts (host, agent, account, checked_at) VALUES (?, ?, ?, ?)",
                                   (*astuple(key), now))
            accepted = {key: _record_reading(connection, key, reading, now, current)
                        for key, reading in readings.items() if current or key in present & roster}
            held = {AccountKey(*tuple(row)[:3]): row["unreachable_at"] for row in connection.execute(
                "SELECT host, agent, account, unreachable_at FROM accounts").fetchall()}
            _create_checks(connection)
            for kind, decide in backoffs:
                result = decide(self._check_row(connection, kind)["result"] or {}, accepted, held)
                if result is not None:
                    _write_check(connection, kind, result)
            if current:
                connection.execute("INSERT OR REPLACE INTO account_check VALUES (1, ?)", (now,))
            return current

    def admit(self, request, record, key, route, *, now, base, issued, **admission):
        with self._check_state(write=True) as connection:
            if seats.issued_request(base, self._check_row(connection, seats.refusal_kind(base))["result"]) != issued:
                return None, seats.RETIRED
            if (prior := self._check_row(connection, request)["result"]) is not None:
                return prior, None
            row = connection.execute("SELECT * FROM accounts WHERE (host, agent, account) = (?, ?, ?)", astuple(key)).fetchone()
            probe = self._check_row(connection, f"usage_probe:{key.host}")["result"]
            usage = row and _account_usage(row, now, probe=probe)
            reason = seats.admit(connection, request, key, route, usage, now=now, **admission)
            if not reason:
                _write_check(connection, request, record)
            return None, reason

    def reservations(self, change, *args, **fields):
        with self._check_state(write=True) as connection:
            seats.create(connection)
            return change(connection, *args, **fields)

    def retire_start(self, request, issued, key, now, **proof):
        with self._check_state(write=True) as connection:
            return seats.retire(connection, request, issued, key, now,
                                read_check=self._check_row, write_check=_write_check, **proof)

    def record_quota_hold(self, key, *, resets_at, now=None, screen=None):
        with (self._check_state(write=True) if screen is not None else self._connect()) as connection:
            if screen is not None:
                name, result, recovered = screen
                prior = self._check_row(connection, name)["result"] or {}
                if result["checked_at"] <= prior.get("checked_at", -inf):
                    return False
                if prior or result["digests"]:
                    _write_check(connection, name, result)
                latest = result["latest"]
                if latest is None or result["digests"].count(latest) <= prior.get("digests", []).count(latest):
                    return False
                row = connection.execute("SELECT * FROM accounts WHERE (host, agent, account) = (?, ?, ?)", astuple(key)).fetchone()
                if row is None or (row["quota_held_at"] or -inf) >= now or recovered(_account_usage(row, now)):
                    return False
            return connection.execute(
                """UPDATE accounts SET quota_until = MAX(COALESCE(quota_until, ?), ?), quota_held_at = ?
                   WHERE (host, agent, account) = (?, ?, ?)""",
                (resets_at, resets_at, time() if now is None else now, *astuple(key))).rowcount == 1

    def list_accounts(self, *, now=None):
        now = time() if now is None else now
        with self._check_state() as connection:
            rows = connection.execute("SELECT * FROM accounts ORDER BY host, agent, account").fetchall()
            hosts = {row["host"] for row in rows}
            probes = {host: self._check_row(connection, f"usage_probe:{host}")["result"] for host in hosts}
            standalone, held = seats.standalone_routes(connection), unserved.active(connection, now)
        return [replace(_account_usage(row, now, standalone.get((row["agent"], row["account"]), ()), probes[row["host"]]),
                        unserved_models=held.get(tuple(row)[:3], ())) for row in rows]

    def record_sign_in_hold(self, key, *, at, until=None):
        held = at if until is None else until
        with self._connect() as connection:
            return _accept(connection, astuple(key), at, "sign_in_held_at = MAX(COALESCE(sign_in_held_at, ?), ?)", held, held)

    def record_blocked_hold(self, key, *, at, until):
        with self._connect() as connection:
            return connection.execute(
                "UPDATE accounts SET blocked_until = MAX(COALESCE(blocked_until, ?), ?) WHERE (host, agent, account) = (?, ?, ?)",
                (until, until, *astuple(key))).rowcount == 1

    def record_unreachable(self, key, *, at, kind=UNREACHABLE, screen=None):
        with self._check_state(write=True) as connection:
            if screen is not None:
                name, digests = screen
                prior = self._check_row(connection, name)["result"] or {}
                if at <= prior.get("checked_at", -inf):
                    return False
                _write_check(connection, name, {"digests": sorted(digests), "checked_at": at})
                if not set(digests) - set(prior.get("digests") or [prior.get("digest")]):
                    return False
            return _hold_unreachable(connection, astuple(key), Unreachable(at, kind))


def _create_checks(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS fleet_checks (
        kind TEXT PRIMARY KEY, requested INTEGER NOT NULL DEFAULT 0, completed INTEGER NOT NULL DEFAULT 0,
        checked_at REAL, result TEXT)""")


def _write_check(connection, kind, result, request_id=0):
    connection.execute("""
        INSERT INTO fleet_checks (kind, completed, checked_at, result) VALUES (?, ?, ?, ?)
        ON CONFLICT (kind) DO UPDATE SET
            completed = MAX(completed, excluded.completed),
            checked_at = MAX(COALESCE(checked_at, excluded.checked_at), excluded.checked_at),
            result = CASE WHEN checked_at IS NULL OR excluded.checked_at > checked_at
                          THEN excluded.result ELSE result END
    """, (kind, request_id, result["checked_at"], json.dumps(result, allow_nan=False)))


def _columns(connection):
    return {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}


def _last_checked_at(connection):
    row = connection.execute("SELECT checked_at FROM account_check WHERE singleton = 1").fetchone()
    return row[0] if row else None


_LATEST_EVIDENCE = ("COALESCE(evidence_at, MAX(COALESCE(observed_at, -1), COALESCE(failure_at, -1), "
                    "COALESCE(unreachable_at, -1)))")


def _accept(connection, identity, at, changes, *values):
    return connection.execute(
        f"UPDATE accounts SET evidence_at = ?, {changes} WHERE (host, agent, account) = (?, ?, ?) AND ? > {_LATEST_EVIDENCE}",
        (at, *values, *identity, at)).rowcount == 1


def _hold_unreachable(connection, identity, outage):
    return _accept(connection, identity, outage.observed_at, "unreachable_at = ?, unreachable_kind = ?, stale = 1, "
                   "failure = NULL, failure_at = NULL", outage.observed_at, outage.kind)


def _record_reading(connection, key, reading, now, current=True):
    identity = astuple(key)
    connection.execute(
        """INSERT INTO accounts (host, agent, account, checked_at) VALUES (?, ?, ?, ?)
           ON CONFLICT (host, agent, account) DO UPDATE SET checked_at = MAX(checked_at, excluded.checked_at)""",
        (*identity, now),
    )
    if current and (reading is None or isinstance(reading, UsageReading) and reading.idle):
        connection.execute("UPDATE accounts SET stale = 1 WHERE (host, agent, account) = (?, ?, ?)", identity)
    if reading is None:
        return False
    if isinstance(reading, Unreachable):
        return _hold_unreachable(connection, identity, reading)
    if isinstance(reading, UsageFailure):
        at = now if reading.observed_at is None else reading.observed_at
        return _accept(connection, identity, at, "failure = ?, failure_at = ?, stale = 1", reading.kind, at)
    if reading.idle:
        confirm_idle(connection, key, reading, now)
        return False
    at = reading.observed_at
    if not _accept(connection, identity, at, "observed_at = ?, windows = ?, stale = 0, confirmed_at = NULL, failure = NULL, "
                   "failure_at = NULL, sign_in_held_at = CASE WHEN sign_in_held_at < ? THEN NULL ELSE sign_in_held_at END, "
                   "unreachable_kind = NULL, unreachable_at = NULL",
                   at, json.dumps([astuple(window) for window in reading.windows]), at):
        return False
    if not any(window.exhausted(now) for window in reading.windows):
        connection.execute(
            """UPDATE accounts SET quota_until = NULL, quota_held_at = NULL
               WHERE (host, agent, account) = (?, ?, ?) AND quota_held_at IS NOT NULL AND quota_held_at < ?""",
            (*identity, at),
        )
    return True


def _account_usage(row, now, standalone_routes=(), probe=None):
    windows = tuple(UsageWindow(*window) for window in json.loads(row["windows"]))
    quota_until = row["quota_until"]
    reason = None
    if row["sign_in_held_at"] is not None:
        reason = SIGN_IN_REQUIRED
    elif row["unreachable_at"] is not None:
        reason = UNREACHABLE
    elif row["blocked_until"] is not None and now < row["blocked_until"]:
        reason = BLOCKED_AT_PROMPT
    elif quota_until is not None and now < quota_until:
        reason = "quota hold"
    elif row["failure"] is not None:
        reason = failure_reason(row["failure"])
    elif any(window.exhausted(now) for window in windows):
        reason = "quota exhausted"
    usage = AccountUsage(
        AccountKey(row["host"], row["agent"], row["account"]), True, None, windows,
        row["observed_at"], row["checked_at"], bool(row["stale"]), quota_until, row["confirmed_at"],
        row["failure"], row["unreachable_kind"], standalone_routes,
    )
    stale = not usage.current(now)
    fresh = usage.fresh_at(now)
    if reason is None and probe and probe["failure"] == "timeout" and (fresh is None or now - fresh > READ_FAILING_AGE):
        previous = usage.checked_at if fresh is not None else None
        last = probe["last_good_at"] if probe["last_good_at"] is not None else previous
        stamp = "never" if last is None else strftime("%Y-%m-%d %H:%M:%S UTC", gmtime(last))
        reason, stale = f"{HOST_TIMEOUT} (last good probe: {stamp})", True
    elif reason is None and stale:
        reason = stale_reason(fresh, now)
    return replace(usage, available=reason is None, reason=reason, stale=stale)


def failure_reason(kind):
    return f"usage read failed: {kind}"


def stale_reason(observed_at, now):
    if observed_at is None:
        return "usage stale: never read"
    minutes = max(0, int((now - observed_at) // 60))
    return f"usage stale: {minutes}m" if minutes < 120 else f"usage stale: {minutes // 60}h"
