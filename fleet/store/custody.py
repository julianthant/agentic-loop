from contextlib import contextmanager
from math import isfinite


NOW = "((julianday('now') - 2440587.5) * 86400.0)"
PROMOTE = f"""UPDATE custody SET state = 'held', since = {NOW}, told = 0 WHERE seq = (
    SELECT MIN(seq) FROM custody WHERE resource = OLD.resource AND state = 'queued')"""

CUSTODY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS custody (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        resource TEXT NOT NULL,
        issue INTEGER NOT NULL,
        dispatch TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('held', 'queued', 'released')),
        since REAL NOT NULL,
        told INTEGER NOT NULL,
        UNIQUE (resource, issue)
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS one_custody_holder ON custody (resource) WHERE state = 'held'",
    """CREATE TABLE IF NOT EXISTS custody_handoffs (
        dispatch TEXT PRIMARY KEY, terminal TEXT NOT NULL, host TEXT NOT NULL
    )""",
    f"""CREATE TRIGGER IF NOT EXISTS pass_released_custody AFTER UPDATE OF state ON custody
    WHEN OLD.state = 'held' AND NEW.state = 'released' BEGIN {PROMOTE}; END""",
    f"""CREATE TRIGGER IF NOT EXISTS pass_dropped_custody AFTER DELETE ON custody
    WHEN OLD.state = 'held' BEGIN {PROMOTE}; END""",
    """CREATE TRIGGER IF NOT EXISTS delete_coder_custody AFTER DELETE ON leases
    WHEN OLD.role = 'coder'
    BEGIN DELETE FROM custody WHERE issue = OLD.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS retell_replaced_custody_holder AFTER UPDATE OF dispatch, terminal ON leases
    WHEN OLD.role = 'coder' AND (OLD.dispatch != NEW.dispatch OR OLD.terminal != NEW.terminal)
    BEGIN UPDATE custody SET told = 0 WHERE issue = OLD.issue AND state = 'held'; END""",
    """UPDATE custody SET dispatch = (SELECT dispatch FROM leases WHERE role = 'coder' AND issue = custody.issue)
    WHERE EXISTS (SELECT 1 FROM leases WHERE role = 'coder' AND issue = custody.issue)
      AND NOT EXISTS (SELECT 1 FROM sqlite_master WHERE name IN ('inherit_live_custody', 'carry_handoff_custody'))""",
    """CREATE TRIGGER IF NOT EXISTS carry_handoff_custody AFTER UPDATE OF dispatch ON leases
    WHEN OLD.role = 'coder' AND OLD.dispatch != NEW.dispatch AND NEW.restarts = OLD.restarts
    BEGIN UPDATE custody SET dispatch = NEW.dispatch WHERE issue = OLD.issue AND dispatch = OLD.dispatch; END""",
    "DROP TRIGGER IF EXISTS inherit_live_custody",
    "DROP TRIGGER IF EXISTS drop_confirmed_exit_custody",
    """CREATE TRIGGER IF NOT EXISTS drop_unreserved_exit_custody AFTER UPDATE OF exited_at ON worker_exits
    WHEN NEW.role = 'coder' AND NEW.exited_at IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM custody_handoffs WHERE dispatch = NEW.dispatch
                      AND terminal = NEW.terminal AND host = NEW.host)
    BEGIN DELETE FROM custody WHERE issue = NEW.issue AND dispatch = NEW.dispatch; END""",
    """CREATE TRIGGER IF NOT EXISTS settle_replaced_custody_handoff AFTER UPDATE OF dispatch ON leases
    WHEN OLD.role = 'coder' AND OLD.dispatch != NEW.dispatch
    BEGIN
        DELETE FROM custody WHERE issue = OLD.issue AND dispatch = OLD.dispatch
            AND NEW.restarts != OLD.restarts AND EXISTS (
                SELECT 1 FROM worker_exits WHERE dispatch = OLD.dispatch AND terminal = OLD.terminal
                    AND host = OLD.host AND exited_at IS NOT NULL);
        DELETE FROM custody_handoffs WHERE dispatch = OLD.dispatch;
    END""",
    """CREATE TRIGGER IF NOT EXISTS forget_closed_custody_handoff AFTER DELETE ON leases
    WHEN OLD.role = 'coder'
    BEGIN DELETE FROM custody_handoffs WHERE dispatch = OLD.dispatch; END""",
    """CREATE TABLE IF NOT EXISTS custody_grants (
        seq INTEGER PRIMARY KEY
    )""",
    """CREATE TABLE IF NOT EXISTS custody_warnings (
        seq INTEGER PRIMARY KEY
    )""",
    """CREATE TABLE IF NOT EXISTS custody_ended (
        seq INTEGER PRIMARY KEY,
        resource TEXT NOT NULL,
        issue INTEGER NOT NULL,
        since REAL NOT NULL,
        ended REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS custody_raised (
        seq INTEGER PRIMARY KEY
    )""",
    """CREATE TRIGGER IF NOT EXISTS retire_custody_notice AFTER UPDATE OF state ON custody
    WHEN OLD.state = 'held' AND NEW.state != 'held'
    BEGIN
        DELETE FROM custody_warnings WHERE seq = OLD.seq;
        DELETE FROM custody_grants WHERE seq = OLD.seq;
    END""",
    """CREATE TRIGGER IF NOT EXISTS retire_deleted_custody_notice AFTER DELETE ON custody
    BEGIN
        DELETE FROM custody_warnings WHERE seq = OLD.seq;
        DELETE FROM custody_grants WHERE seq = OLD.seq;
    END""",
    """CREATE TRIGGER IF NOT EXISTS retire_custody_raised AFTER DELETE ON custody
    BEGIN DELETE FROM custody_raised WHERE seq = OLD.seq; END""",
)


def migrate_custody(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(custody)")}
    if "opened" in columns:
        connection.execute(
            "INSERT OR IGNORE INTO custody_grants (seq) SELECT seq FROM custody WHERE opened != 0")
        connection.execute("ALTER TABLE custody DROP COLUMN opened")
    warning_columns = {row["name"] for row in connection.execute("PRAGMA table_info(custody_warnings)")}
    if "since" not in warning_columns:
        return
    connection.execute("ALTER TABLE custody_warnings RENAME TO custody_warnings_v1")
    connection.execute("CREATE TABLE custody_warnings (seq INTEGER PRIMARY KEY)")
    connection.execute(
        """INSERT OR IGNORE INTO custody_warnings (seq)
           SELECT custody.seq FROM custody_warnings_v1 AS previous
           JOIN custody ON custody.resource = previous.resource AND custody.issue = previous.issue
               AND custody.since = previous.since AND custody.state = 'held'""")
    connection.execute("DROP TABLE custody_warnings_v1")


DEFAULT_MINUTES = 60


class NotHolder(Exception):
    pass


def take(store, resource, issue, *, dispatch, terminal, acquire=True, budget=None):
    with store.owned_lease(issue, "coder", dispatch=dispatch, terminal=terminal):
        db = store._connection
        now = store._clock()
        row = db.execute("SELECT seq, state FROM custody WHERE resource = ? AND issue = ?",
                         (resource, issue)).fetchone()
        state = row["state"] if row else None
        if not acquire and state != "held":
            raise NotHolder(f"{resource} is no longer configured; issue {issue} cannot acquire it.")
        fresh = False
        if state in (None, "released"):
            busy = db.execute("SELECT 1 FROM custody WHERE resource = ? AND state = 'held'", (resource,)).fetchone()
            db.execute("DELETE FROM custody WHERE resource = ? AND issue = ?", (resource, issue))
            fresh = not busy
            held = 0 if busy else 1
            cursor = db.execute(
                "INSERT INTO custody (resource, issue, dispatch, state, since, told) VALUES (?, ?, ?, ?, ?, ?)",
                (resource, issue, dispatch, "queued" if busy else "held", now, held))
            if held:
                db.execute("INSERT INTO custody_grants (seq) VALUES (?)", (cursor.lastrowid,))
        else:
            fresh = state == "held" and db.execute(
                "SELECT 1 FROM custody_grants WHERE seq = ?", (row["seq"],)).fetchone() is None
            db.execute("UPDATE custody SET dispatch = ?, told = (state = 'held') WHERE resource = ? AND issue = ?",
                       (dispatch, resource, issue))
            if fresh:
                db.execute("INSERT INTO custody_grants (seq) VALUES (?)", (row["seq"],))
        holder, queue = _line(db, resource)
        waiting = [row["issue"] for row in queue]
        result = {"granted": holder["issue"] == issue, "holder": holder["issue"],
                  "position": waiting.index(issue) + 1 if issue in waiting else 0}
        if result["granted"] and budget is not None and holder is not None and holder["issue"] == issue:
            result["fresh"] = fresh
            result |= figures(holder["since"], now, budget)
        return result


def release(store, resource, issue, *, dispatch, terminal):
    with store.owned_lease(issue, "coder", dispatch=dispatch, terminal=terminal):
        if _record_end(store, resource, issue) not in ("held", "released"):
            raise NotHolder(f"Issue {issue} does not hold {resource}.")
        store._connection.execute(
            "UPDATE custody SET state = 'released' WHERE resource = ? AND issue = ?", (resource, issue))


def force_release(store, resource, issue):
    with store._transaction(immediate=True):
        if _record_end(store, resource, issue) not in ("held", "released"):
            raise NotHolder(f"Issue {issue} does not hold {resource}.")
        store._connection.execute(
            "UPDATE custody SET state = 'released' WHERE resource = ? AND issue = ?", (resource, issue))


def reorder(store, resource, issues):
    with store._transaction(immediate=True):
        db = store._connection
        rows = {row["issue"]: row for row in db.execute(
            "SELECT * FROM custody WHERE resource = ? AND state != 'released' ORDER BY seq", (resource,))}
        if absent := [issue for issue in issues if issue not in rows]:
            raise NotHolder(f"Issue {absent[0]} neither holds nor waits for {resource}.")
        queued = [issue for issue, row in rows.items() if row["state"] == "queued"]
        named = [issue for issue in dict.fromkeys(issues) if issue in queued]
        db.execute("DELETE FROM custody WHERE resource = ? AND state = 'queued'", (resource,))
        db.executemany(
            "INSERT INTO custody (resource, issue, dispatch, state, since, told) VALUES (?, ?, ?, ?, ?, ?)",
            [tuple(rows[issue])[1:] for issue in dict.fromkeys(named + queued)])
        return listing(store, resource)


@contextmanager
def preserve_handoff(store, issue, session):
    with store.owned_lease(issue, "coder", dispatch=session.dispatch, terminal=session.terminal):
        store._connection.execute("INSERT OR REPLACE INTO custody_handoffs VALUES (?, ?, ?)",
                                  (session.dispatch, session.terminal, session.host))
    try:
        yield
    finally:
        drop_exited(store, issue, session)


def drop_exited(store, issue, session):
    identity = session.dispatch, session.terminal, session.host
    with store._transaction(immediate=True):
        db = store._connection
        db.execute("DELETE FROM custody_handoffs WHERE dispatch = ? AND terminal = ? AND host = ?", identity)
        db.execute(
            "DELETE FROM custody WHERE issue = ? AND dispatch = ? AND EXISTS ("
            "SELECT 1 FROM worker_exits WHERE dispatch = custody.dispatch AND terminal = ? AND host = ? "
            "AND exited_at IS NOT NULL)", (issue, *identity))


def budget_minutes(entry):
    raw = entry.get("max_minutes", DEFAULT_MINUTES) if isinstance(entry, dict) else DEFAULT_MINUTES
    if type(raw) not in (int, float) or not isfinite(raw) or not raw > 0:
        return DEFAULT_MINUTES
    return raw


def figures(since, now, budget):
    elapsed = max(0.0, now - since) / 60
    if elapsed >= budget:
        left, over = 0, elapsed - budget
    else:
        left, over = budget - elapsed, 0
    return {"budget": budget, "elapsed": elapsed, "left": left, "over": over}


def holds(store):
    return [dict(row) for row in store._connection.execute(
        "SELECT seq, resource, issue, dispatch, since FROM custody WHERE state = 'held' ORDER BY resource")]


def ended(store):
    return [dict(row) for row in store._connection.execute(
        "SELECT seq, resource, issue, since, ended FROM custody_ended ORDER BY seq")]


def listing(store, resource):
    holder, queue = _line(store._connection, resource)
    return {"holder": holder, "queue": queue}


def waiting(store):
    return [dict(row) for row in store._connection.execute(
        "SELECT seq, resource, issue, state, dispatch FROM custody JOIN leases USING (issue, dispatch) "
        "WHERE role = 'coder' AND (state = 'queued' OR state = 'held' AND told = 0) ORDER BY seq")]


def parked(store, issue, *, exited):
    row = store._connection.execute(
        "SELECT state FROM custody JOIN leases USING (issue, dispatch) "
        "WHERE role = 'coder' AND issue = ? AND (state = 'queued' OR state = 'held' AND told = 0) "
        "ORDER BY (state = 'held') DESC LIMIT 1", (issue,)).fetchone()
    return row is not None and (not exited or row["state"] == "queued")


def involved(store, resource, issue):
    return _state(store._connection, resource, issue) is not None


def named(store):
    return [row["resource"] for row in store._connection.execute(
        "SELECT DISTINCT resource FROM custody WHERE state != 'released' ORDER BY resource")]


def grant_pending(store, seq, issue, session):
    if not store._connection.execute(
            "SELECT 1 FROM custody WHERE seq = ? AND state = 'held' AND told = 0", (seq,)).fetchone():
        return False
    return any(lease.issue == issue and lease.role == "coder" and not lease.exited
               and lease.session.worker_identity == session.worker_identity for lease in store.list_leases())


def told(store, seq, issue, session):
    with store._transaction(immediate=True):
        if not grant_pending(store, seq, issue, session):
            return
        store._connection.execute("UPDATE custody SET told = 1 WHERE seq = ?", (seq,))
        store._connection.execute(
            "UPDATE leases SET updated_at = ?, prompted_at = NULL WHERE issue = ? AND role = 'coder'",
            (store._clock(), issue))


def warning_open(store, seq):
    db = store._connection
    held = db.execute("SELECT 1 FROM custody WHERE seq = ? AND state = 'held'", (seq,)).fetchone()
    if held is None:
        return False
    return db.execute("SELECT 1 FROM custody_warnings WHERE seq = ?", (seq,)).fetchone() is None


def mark_warned(store, seq):
    with store._transaction(immediate=True):
        if not warning_open(store, seq):
            return False
        store._connection.execute("INSERT INTO custody_warnings (seq) VALUES (?)", (seq,))
        return True


def note_raised(store, seqs):
    if not seqs:
        return
    with store._transaction(immediate=True):
        store._connection.executemany(
            "INSERT OR IGNORE INTO custody_raised SELECT seq FROM custody WHERE seq = ? AND state = 'held'",
            [(seq,) for seq in seqs])
        # Release may have recorded the hold after the loop read it.
        store._connection.executemany("DELETE FROM custody_ended WHERE seq = ?", [(seq,) for seq in seqs])


def _record_end(store, resource, issue):
    row = store._connection.execute(
        "SELECT seq, state, since FROM custody WHERE resource = ? AND issue = ?", (resource, issue)).fetchone()
    if row is not None and row["state"] == "held":
        reported = store._connection.execute("DELETE FROM custody_raised WHERE seq = ?", (row["seq"],))
        if not reported.rowcount:
            store._connection.execute(
                "INSERT OR IGNORE INTO custody_ended (seq, resource, issue, since, ended) VALUES (?, ?, ?, ?, ?)",
                (row["seq"], resource, issue, row["since"], store._clock()))
    return row["state"] if row else None


def _state(db, resource, issue):
    row = db.execute("SELECT state FROM custody WHERE resource = ? AND issue = ?", (resource, issue)).fetchone()
    return row and row["state"]


def _line(db, resource):
    rows = db.execute("SELECT issue, state, since FROM custody WHERE resource = ? AND state != 'released' "
                      "ORDER BY seq", (resource,)).fetchall()
    holder = next(({"issue": row["issue"], "since": row["since"]} for row in rows if row["state"] == "held"), None)
    return holder, [{"issue": row["issue"], "since": row["since"]} for row in rows if row["state"] == "queued"]
