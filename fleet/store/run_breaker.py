import json

from fleet.store.runs import _database, _remember_base, _remember_green, _settled_red


def awaiting_admission(path):
    with _database(path) as connection:
        return bool(connection.execute(
            "SELECT 1 FROM full_suite_outbox o WHERE NOT EXISTS "
            "(SELECT 1 FROM full_suite_filed WHERE id = o.id AND step = 'admitted') LIMIT 1").fetchone())


def settle_admission(path, run, reason, day, *, cap, steps):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ident = run["id"]
        row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM full_suite_filed WHERE id = o.id AND step = 'admitted') AS admitted "
            "FROM full_suite_outbox o WHERE o.id = ?", (ident,)).fetchone()
        if row is None or row["admitted"]:
            return row is not None
        cap_day = None
        if not reason:
            used = _used_capacity(connection, day)
            if _create_count(connection, day) >= cap or used + len(steps) > cap:
                reason, cap_day = cap_reason(cap), day
        connection.execute("DELETE FROM full_suite_trips WHERE active = 0 AND woken = 1 "
                           "AND id NOT IN (SELECT id FROM full_suite_outbox)")
        latest = connection.execute("SELECT position FROM full_suite_admission").fetchone()
        active = latest is None or run["position"] > latest["position"]
        if active:
            connection.execute("DELETE FROM full_suite_admission")
            connection.execute("INSERT INTO full_suite_admission VALUES (?)", (run["position"],))
            connection.execute("UPDATE full_suite_trips SET active = 0 WHERE active = 1")
        if reason:
            connection.execute("INSERT INTO full_suite_trips (id, sha, reason, day, active) VALUES (?, ?, ?, ?, ?)",
                               (ident, run["sha"], reason, cap_day, active))
            connection.execute("DELETE FROM full_suite_outbox WHERE id = ?", (ident,))
        else:
            connection.execute("INSERT OR IGNORE INTO full_suite_filed VALUES (?, 'admitted')", (ident,))
            connection.executemany("INSERT OR IGNORE INTO full_suite_create_slots VALUES (?, ?, NULL)",
                                   ((ident, step) for step in steps))
            if run["comparison"] is not None:
                _remember_base(connection, run["sha"], _settled_red(run["comparison"]))
                green = connection.execute("SELECT paths FROM full_suite_admission_green WHERE id = ?", (ident,))
                if row := green.fetchone():
                    _remember_green(connection, run["sha"], json.loads(row["paths"]))
        connection.execute("DELETE FROM full_suite_admission_green WHERE id = ?", (ident,))
        return not reason


def pending_wakes(path):
    with _database(path) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT id, sha, reason FROM full_suite_trips WHERE woken = 0 ORDER BY rowid")]


def mark_woken(path, ident):
    with _database(path) as connection:
        connection.execute("UPDATE full_suite_trips SET woken = 1 WHERE id = ?", (ident,))


ESCALATIONS = """CREATE TABLE IF NOT EXISTS full_suite_escalations (
    id TEXT PRIMARY KEY, first TEXT NOT NULL, first_sha TEXT NOT NULL, first_log TEXT, latest TEXT NOT NULL,
    sha TEXT NOT NULL, log TEXT, reason TEXT NOT NULL, count INTEGER NOT NULL, woken INTEGER NOT NULL DEFAULT 0)"""
FIELDS = "id, first, first_sha, first_log, latest, sha, log, reason, count"


def escalate_not_runs(path, limit):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(ESCALATIONS)
        streak = []
        for row in connection.execute("SELECT id, sha, outcome, reason, log FROM full_suite_runs ORDER BY rowid DESC"):
            if row["outcome"] != "not run":
                break
            streak.append(dict(row) | {"reason": row["reason"] or "no reason recorded"})
        if len(streak) < limit:
            connection.execute("DELETE FROM full_suite_escalations")
            return None
        latest, first = streak[0], streak[-1]
        segment = latest
        for row in streak[1:]:
            if row["reason"] != latest["reason"]:
                break
            segment = row
        connection.execute("DELETE FROM full_suite_escalations WHERE woken = 1 AND id != ?", (segment["id"],))
        connection.execute(f"INSERT OR IGNORE INTO full_suite_escalations ({FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (segment["id"], first["id"], first["sha"], first["log"], latest["id"], latest["sha"],
                            latest["log"], latest["reason"], len(streak)))
        return dict(connection.execute(f"SELECT {FIELDS} FROM full_suite_escalations WHERE id = ?",
                                       (segment["id"],)).fetchone())


def pending_escalations(path):
    with _database(path) as connection:
        connection.execute(ESCALATIONS)
        return [dict(row) for row in connection.execute(
            f"SELECT {FIELDS} FROM full_suite_escalations WHERE woken = 0 ORDER BY rowid")]


def mark_escalated(path, ident):
    with _database(path) as connection:
        connection.execute(ESCALATIONS)
        connection.execute("UPDATE full_suite_escalations SET woken = 1 WHERE id = ?", (ident,))


def cap_reason(cap):
    return f"the daily auto-filed ticket cap of {cap} leaves no room for this run"


def _create_count(connection, day):
    return connection.execute("SELECT COUNT(*) FROM full_suite_creates WHERE day = ?", (day,)).fetchone()[0]


def _used_capacity(connection, day):
    return connection.execute(
        "SELECT (SELECT COUNT(*) FROM full_suite_creates WHERE day = ?) + "
        "(SELECT COUNT(*) FROM full_suite_create_slots s WHERE NOT EXISTS "
        "(SELECT 1 FROM full_suite_creates c WHERE c.day = ? AND c.identity = s.identity))", (day, day)).fetchone()[0]


def charge_create(path, clock, ident, step, identity, cap):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        day = int(clock() // 86400)
        if connection.execute("SELECT 1 FROM full_suite_creates WHERE day = ? AND identity = ?",
                              (day, identity)).fetchone():
            return True, day
        slot = connection.execute(
            "SELECT 1 FROM full_suite_create_slots s WHERE id = ? AND step = ? AND NOT EXISTS "
            "(SELECT 1 FROM full_suite_creates c WHERE c.day = ? AND c.identity = s.identity)",
            (ident, step, day)).fetchone()
        if _used_capacity(connection, day) + (not slot) > cap:
            return False, day
        connection.execute("DELETE FROM full_suite_creates WHERE day < ?", (day,))
        connection.execute("INSERT INTO full_suite_creates VALUES (?, ?)", (day, identity))
        connection.execute("UPDATE full_suite_create_slots SET identity = ? WHERE id = ? AND step = ?",
                           (identity, ident, step))
        return True, day


def defer_filing(path, run, reason, day):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        latest = connection.execute("SELECT position FROM full_suite_admission").fetchone()
        active = latest is not None and run["position"] == latest["position"]
        connection.execute(
            "INSERT OR IGNORE INTO full_suite_trips (id, sha, reason, day, active) VALUES (?, ?, ?, ?, ?)",
            (run["id"], run["sha"], reason, day, active))
