PARKED_WAITS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS parked_waits (
        repository TEXT NOT NULL, issue INTEGER NOT NULL, request TEXT NOT NULL, dispatch TEXT,
        wait TEXT NOT NULL, cleared_at REAL NOT NULL, PRIMARY KEY (repository, issue)
    )""",
)


def cleared_waits(store, repository):
    return {row["issue"]: dict(row) for row in store._connection.execute(
        "SELECT * FROM parked_waits WHERE repository = ?", (repository,))}


def clear_wait(store, state, *, request, notes):
    with store._transaction(immediate=True):
        if not store.match_unleased_round(state):
            return False
        store._connection.execute(
            "INSERT OR REPLACE INTO parked_waits (repository, issue, request, dispatch, wait, cleared_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (*state.key, request, state.dispatch, state.blocked, store._clock()))
        store._connection.execute("UPDATE tickets SET notes = ? WHERE repository = ? AND issue = ?",
                                  (notes, *state.key))
        return True
