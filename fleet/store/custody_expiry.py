SCHEMA = (
    """CREATE TABLE IF NOT EXISTS custody_ended (
        seq INTEGER PRIMARY KEY,
        resource TEXT NOT NULL,
        issue INTEGER NOT NULL,
        since REAL NOT NULL,
        ended REAL NOT NULL,
        tier TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS custody_expiry (
        seq INTEGER PRIMARY KEY,
        resource TEXT NOT NULL,
        issue INTEGER NOT NULL,
        since REAL NOT NULL,
        tier TEXT NOT NULL,
        deadline REAL NOT NULL,
        reason TEXT NOT NULL,
        delivery INTEGER NOT NULL DEFAULT 0
    )""",
)


def migrate(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(custody_ended)")}
    if "tier" not in columns:
        db.execute("ALTER TABLE custody_ended ADD COLUMN tier TEXT")


def release(store, seq, resource, issue, since, ended):
    store._connection.execute(
        """INSERT OR IGNORE INTO custody_ended (seq, resource, issue, since, ended, tier)
        VALUES (?, ?, ?, ?, ?, (SELECT tier FROM leases WHERE issue = ? AND role = 'coder'))""",
        (seq, resource, issue, since, ended, issue),
    )


def ended(store):
    return [dict(row) for row in store._connection.execute(
        """SELECT seq, resource, issue, since, ended, tier FROM custody_ended
        WHERE seq NOT IN (SELECT seq FROM custody_expiry) ORDER BY seq""")]


def claimed(store):
    return {row["seq"] for row in store._connection.execute(
        "SELECT e.seq FROM custody_expiry e JOIN custody c ON c.seq = e.seq WHERE c.state = 'held'")}


def record_scan(store, candidates, in_budget):
    if not candidates and not in_budget:
        return
    with store._transaction(immediate=True):
        store._connection.executemany(
            """INSERT OR IGNORE INTO custody_expiry (seq, resource, issue, since, tier, deadline, reason)
            SELECT :seq, :resource, :issue, :since, :tier, :at, :reason
            WHERE EXISTS (SELECT 1 FROM custody WHERE seq = :seq AND since = :since AND state = 'held')
               OR EXISTS (SELECT 1 FROM custody_ended WHERE seq = :seq AND since = :since AND ended >= :at)""", candidates)
        store._connection.executemany(
            """DELETE FROM custody_ended WHERE seq = ?
            AND NOT EXISTS (SELECT 1 FROM custody_expiry WHERE seq = custody_ended.seq)""",
            ((seq,) for seq in in_budget))


def pending(store, *, include_delivered):
    return [dict(row) for row in store._connection.execute(
        """SELECT e.seq, e.resource, e.issue, e.since, e.tier, e.deadline, e.reason, e.delivery, c.seq IS NOT NULL AS held
        FROM custody_expiry e LEFT JOIN custody c ON c.seq = e.seq AND c.state = 'held'
        WHERE e.delivery < 2 AND (? OR e.delivery = 0 OR c.seq IS NULL) ORDER BY e.seq""", (include_delivered,))]


def acknowledge(store, seq, *, held):
    with store._transaction(immediate=True):
        store._connection.execute("UPDATE custody_expiry SET delivery = max(delivery, ?) WHERE seq = ?",
                                  (1 if held else 2, seq))
        if not held:
            store._connection.execute("DELETE FROM custody_ended WHERE seq = ?", (seq,))
