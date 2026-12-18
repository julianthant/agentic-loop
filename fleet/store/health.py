import sqlite3
from contextlib import closing, contextmanager

from . import execution
from .accounts import AccountsStore, _account_usage
from .database import connect
from .errors import StoreError
from .leases import ProjectStore
from .seats import RESERVATION_AGE


@contextmanager
def inspected(path):
    try:
        with closing(connect(path, read_only=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise StoreError("Database integrity check failed")
            yield db
    except (sqlite3.Error, ValueError, KeyError, TypeError, IndexError) as error:
        raise StoreError("Cannot inspect Fleet database") from error


def project_state(path, accounts, now):
    with inspected(path) as db:
        store = ProjectStore(db, lambda: now, accounts=accounts)
        _, mode, choices = execution.snapshot(store)
        return mode, sum(selected for _, selected, _ in choices.values()), store.list_leases(), store.move_requests()


def account_state(path, now):
    with inspected(path) as db:
        loop = AccountsStore._check_row(db, "loop")["result"] or {}
        usage = [_account_usage(row, now) for row in db.execute("SELECT * FROM accounts")]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        stuck = db.execute("SELECT count(*) FROM decisions WHERE kind = 'stuck' AND answer IS NULL").fetchone()[0] \
            if "decisions" in tables else 0
        pending = set()
        if "seat_reservations" in tables:
            pending = {row[0] for row in db.execute("""
                SELECT dispatch FROM seat_reservations
                WHERE settled_at IS NULL AND slot != 'null' AND dispatch IS NOT NULL AND reserved_at < ?
            """, (now - RESERVATION_AGE,))}
        pulls = {row["kind"]: AccountsStore._check_row(db, row["kind"])["result"]
                 for row in db.execute("SELECT kind FROM fleet_checks WHERE kind LIKE 'pull:%'")}
        return loop, usage, stuck, pending, pulls
