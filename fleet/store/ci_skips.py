CI_SKIPS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ci_skips (
        repository TEXT NOT NULL, issue INTEGER NOT NULL, head_sha TEXT NOT NULL,
        reason TEXT NOT NULL, comment TEXT NOT NULL, recorded_at REAL NOT NULL,
        PRIMARY KEY (repository, issue, head_sha)
    )""",
)


def ci_skip(store, repo, issue, sha):
    row = store._connection.execute(
        "SELECT * FROM ci_skips WHERE repository = ? AND issue = ? AND head_sha = ?", (repo, issue, sha)).fetchone()
    return dict(row) if row else None


def record_ci_skip(store, current, reason, comment):
    with store._transaction(immediate=True):
        state = store.ticket_round(*current.key)
        if state is None or (state.state, state.head_sha) != ("ci_pending", current.head_sha):
            return False
        recorded = store._connection.execute(
            "INSERT OR IGNORE INTO ci_skips VALUES (?, ?, ?, ?, ?, ?)",
            (*current.key, current.head_sha, reason, comment, store._clock()))
        if recorded.rowcount:
            store._connection.execute("UPDATE tickets SET updated_at = MAX(?, updated_at + 0.001) "
                                      "WHERE repository = ? AND issue = ?", (store._clock(), *current.key))
        return True


def withdraw_ci_skip(store, current):
    with store._transaction(immediate=True):
        if (current.state != "ci_green" or not store.match_unleased_round(current)
                or not ci_skip(store, *current.key, current.head_sha)):
            return False
        store._connection.execute("DELETE FROM ci_skips WHERE repository = ? AND issue = ? AND head_sha = ?",
                                  (*current.key, current.head_sha))
        store._connection.execute("UPDATE tickets SET state = 'ci_pending', updated_at = ? "
                                  "WHERE repository = ? AND issue = ?", (store._clock(), *current.key))
        return True
