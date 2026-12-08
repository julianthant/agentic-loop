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
    # Older custody rows kept the dispatch that first took the resource, even after handoff.
    """UPDATE custody SET dispatch = (SELECT dispatch FROM leases WHERE role = 'coder' AND issue = custody.issue)
    WHERE EXISTS (SELECT 1 FROM leases WHERE role = 'coder' AND issue = custody.issue)
      AND NOT EXISTS (SELECT 1 FROM sqlite_master WHERE name = 'inherit_live_custody')""",
    # Keep custody bound to an observed-dead worker until its exit receipt arrives.
    """CREATE TRIGGER IF NOT EXISTS inherit_live_custody AFTER UPDATE OF dispatch ON leases
    WHEN OLD.role = 'coder' AND OLD.dispatch != NEW.dispatch
    BEGIN
        DELETE FROM custody WHERE issue = OLD.issue AND dispatch = OLD.dispatch AND EXISTS (
            SELECT 1 FROM worker_exits WHERE dispatch = OLD.dispatch AND terminal = OLD.terminal
              AND exited_at IS NOT NULL);
        UPDATE custody SET dispatch = NEW.dispatch WHERE issue = OLD.issue AND dispatch = OLD.dispatch
          AND COALESCE(json_extract(OLD.harness, '$.liveness'), '') NOT IN ('exited', 'dead')
          AND COALESCE(json_extract(OLD.harness, '$.terminal_state'), '') NOT IN ('exited', 'released');
    END""",
    """CREATE TRIGGER IF NOT EXISTS drop_confirmed_exit_custody AFTER UPDATE OF exited_at ON worker_exits
    WHEN NEW.role = 'coder' AND NEW.exited_at IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM leases WHERE issue = NEW.issue AND role = 'coder'
          AND dispatch = NEW.dispatch AND terminal != NEW.terminal)
    BEGIN DELETE FROM custody WHERE issue = NEW.issue AND dispatch = NEW.dispatch; END""",
)


class NotHolder(Exception):
    pass


def take(store, resource, issue, *, dispatch, terminal, acquire=True):
    with store.owned_lease(issue, "coder", dispatch=dispatch, terminal=terminal):
        db = store._connection
        row = db.execute("SELECT state, dispatch FROM custody WHERE resource = ? AND issue = ?",
                         (resource, issue)).fetchone()
        state = row and row["state"]
        if not acquire and state != "held":
            raise NotHolder(f"{resource} is no longer configured; issue {issue} cannot acquire it.")
        if state in (None, "released"):
            busy = db.execute("SELECT 1 FROM custody WHERE resource = ? AND state = 'held'", (resource,)).fetchone()
            db.execute("DELETE FROM custody WHERE resource = ? AND issue = ?", (resource, issue))
            db.execute("INSERT INTO custody (resource, issue, dispatch, state, since, told) VALUES (?, ?, ?, ?, ?, ?)",
                       (resource, issue, dispatch, "queued" if busy else "held", store._clock(), 0 if busy else 1))
        else:
            if row["dispatch"] != dispatch:
                raise NotHolder(f"Waiting for the previous coder's exit confirmation for {resource}.")
            db.execute("UPDATE custody SET told = (state = 'held') WHERE resource = ? AND issue = ?", (resource, issue))
        holder, queue = _line(db, resource)
    waiting = [row["issue"] for row in queue]
    return {"granted": holder["issue"] == issue, "holder": holder["issue"],
            "position": waiting.index(issue) + 1 if issue in waiting else 0}


def release(store, resource, issue, *, dispatch, terminal):
    with store.owned_lease(issue, "coder", dispatch=dispatch, terminal=terminal):
        state = _state(store._connection, resource, issue)
        if state not in ("held", "released"):
            raise NotHolder(f"Issue {issue} does not hold {resource}.")
        store._connection.execute(
            "UPDATE custody SET state = 'released' WHERE resource = ? AND issue = ?", (resource, issue))


def force_release(store, resource, issue):
    with store._transaction(immediate=True):
        if _state(store._connection, resource, issue) not in ("held", "released"):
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


def drop_exited(store, issue, session):
    with store._transaction(immediate=True):
        if any(lease.issue == issue and lease.role == "coder" and lease.exited
               and lease.session.worker_identity == session.worker_identity for lease in store.list_leases()):
            store._connection.execute("DELETE FROM custody WHERE issue = ?", (issue,))


def holds(store):
    return [dict(row) for row in store._connection.execute(
        "SELECT resource, issue, since FROM custody WHERE state = 'held' ORDER BY resource")]


def listing(store, resource):
    holder, queue = _line(store._connection, resource)
    return {"holder": holder, "queue": queue}


def waiting(store):
    return [dict(row) for row in store._connection.execute(
        "SELECT seq, resource, issue, state, dispatch FROM custody "
        "WHERE state = 'queued' OR state = 'held' AND told = 0 ORDER BY seq")]


def parked(store, issue, *, exited):
    row = store._connection.execute(
        "SELECT state FROM custody WHERE issue = ? AND (state = 'queued' OR state = 'held' AND told = 0) "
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


def _state(db, resource, issue):
    row = db.execute("SELECT state FROM custody WHERE resource = ? AND issue = ?", (resource, issue)).fetchone()
    return row and row["state"]


def _line(db, resource):
    rows = db.execute("SELECT issue, state, since FROM custody WHERE resource = ? AND state != 'released' "
                      "ORDER BY seq", (resource,)).fetchall()
    holder = next(({"issue": row["issue"], "since": row["since"]} for row in rows if row["state"] == "held"), None)
    return holder, [{"issue": row["issue"], "since": row["since"]} for row in rows if row["state"] == "queued"]
