from fleet.store.runs import _database


def settle_admission(path, run, reason, cap_day):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ident = run["id"]
        if not connection.execute("SELECT 1 FROM full_suite_outbox WHERE id = ?", (ident,)).fetchone():
            return
        connection.execute("DELETE FROM full_suite_trips WHERE active = 0 AND woken = 1")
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


def pending_wakes(path):
    with _database(path) as connection:
        return [dict(row) for row in connection.execute(
            "SELECT id, sha, reason FROM full_suite_trips WHERE woken = 0 ORDER BY rowid")]


def mark_woken(path, ident):
    with _database(path) as connection:
        connection.execute("UPDATE full_suite_trips SET woken = 1 WHERE id = ?", (ident,))


def _create_count(connection, day):
    return connection.execute("SELECT COUNT(*) FROM full_suite_creates WHERE day = ?", (day,)).fetchone()[0]


def charged_creates(path, day):
    with _database(path) as connection:
        return _create_count(connection, day)


def charge_create(path, day, identity, cap):
    with _database(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute("SELECT 1 FROM full_suite_creates WHERE day = ? AND identity = ?",
                              (day, identity)).fetchone():
            return False
        if _create_count(connection, day) >= cap:
            return None
        connection.execute("DELETE FROM full_suite_creates WHERE day < ?", (day,))
        connection.execute("INSERT INTO full_suite_creates VALUES (?, ?)", (day, identity))
        return True


def release_create(path, day, identity):
    with _database(path) as connection:
        connection.execute("DELETE FROM full_suite_creates WHERE day = ? AND identity = ?", (day, identity))
