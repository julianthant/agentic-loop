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


def mark_woken(path, trips):
    with _database(path) as connection:
        connection.executemany("UPDATE full_suite_trips SET woken = 1 WHERE id = :id", trips)


ESCALATIONS = """CREATE TABLE IF NOT EXISTS full_suite_escalations (
    id TEXT PRIMARY KEY, first TEXT NOT NULL, first_sha TEXT NOT NULL, first_log TEXT, latest TEXT NOT NULL,
    sha TEXT NOT NULL, log TEXT, reason TEXT NOT NULL, count INTEGER NOT NULL, woken INTEGER NOT NULL DEFAULT 0)"""
FIELDS = "id, first, first_sha, first_log, latest, sha, log, reason, count"


STREAK = """CREATE TABLE IF NOT EXISTS full_suite_streak (
    slot INTEGER PRIMARY KEY CHECK (slot = 1), cursor INTEGER NOT NULL, count INTEGER NOT NULL, reason TEXT,
    segment TEXT, first TEXT, first_sha TEXT, first_log TEXT)"""
STREAK_FIELDS = ("cursor", "count", "reason", "segment", "first", "first_sha", "first_log")


def record_not_runs(path, limit):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(ESCALATIONS)
        connection.execute(STREAK)
        row = connection.execute(f"SELECT {', '.join(STREAK_FIELDS)} FROM full_suite_streak").fetchone()
        streak = dict(row) if row else dict.fromkeys(STREAK_FIELDS) | {"cursor": 0, "count": 0}
        for run in connection.execute("SELECT rowid, id, sha, outcome, reason, log FROM full_suite_runs "
                                      "WHERE rowid > ? ORDER BY rowid", (streak["cursor"],)).fetchall():
            streak["cursor"] = run["rowid"]
            if run["outcome"] != "not run":
                streak.update(dict.fromkeys(STREAK_FIELDS[2:]), count=0)
                connection.execute("DELETE FROM full_suite_escalations WHERE woken = 1")
                continue
            reason = run["reason"] or "no reason recorded"
            if not streak["count"]:
                streak.update(first=run["id"], first_sha=run["sha"], first_log=run["log"])
            streak["count"] += 1
            if reason != streak["reason"]:
                streak.update(reason=reason, segment=run["id"])
                connection.execute("DELETE FROM full_suite_escalations WHERE woken = 1")
            if streak["count"] >= limit:
                connection.execute(
                    f"INSERT OR IGNORE INTO full_suite_escalations ({FIELDS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (streak["segment"], streak["first"], streak["first_sha"], streak["first_log"], run["id"],
                     run["sha"], run["log"], reason, streak["count"]))
        connection.execute(f"INSERT OR REPLACE INTO full_suite_streak (slot, {', '.join(STREAK_FIELDS)}) "
                           f"VALUES (1, {', '.join('?' * len(STREAK_FIELDS))})",
                           [streak[field] for field in STREAK_FIELDS])
        if streak["count"] < limit:
            return None
        alert = connection.execute(f"SELECT {FIELDS} FROM full_suite_escalations WHERE id = ?",
                                   (streak["segment"],)).fetchone()
        return dict(alert) if alert else None


def pending_escalations(path):
    with _database(path) as connection:
        connection.execute(ESCALATIONS)
        return [dict(row) for row in connection.execute(
            f"SELECT {FIELDS} FROM full_suite_escalations WHERE woken = 0 ORDER BY rowid")]


def mark_escalated(path, alerts):
    with _database(path) as connection:
        connection.execute(ESCALATIONS)
        connection.executemany("UPDATE full_suite_escalations SET woken = 1 WHERE id = :id", alerts)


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


def active_trips(path):
    with _database(path) as connection:
        return {row["id"] for row in connection.execute("SELECT id FROM full_suite_trips WHERE active = 1")}
