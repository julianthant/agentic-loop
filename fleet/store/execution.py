def create_execution(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS execution (
        id INTEGER PRIMARY KEY CHECK (id = 1), revision INTEGER NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('running', 'paused', 'stopped')))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS selections (
        leader INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL, selected INTEGER NOT NULL CHECK (selected IN (0, 1)),
        priority INTEGER NOT NULL CHECK (priority BETWEEN 0 AND 9))""")


def state(store):
    row = store._connection.execute("SELECT revision, mode FROM execution WHERE id = 1").fetchone()
    return tuple(row) if row else (0, "paused")


def snapshot(store):
    with store._transaction():
        if not store._connection.in_transaction:
            store._connection.execute("BEGIN")
        revision, mode = state(store)
        choices = {leader: (key, bool(selected), priority) for leader, key, selected, priority in
                   store._connection.execute("SELECT leader, fingerprint, selected, priority FROM selections")}
        return revision, mode, choices


def update(store, revision, mode, changes):
    with store._transaction(immediate=True):
        if state(store)[0] != revision:
            return False
        store._connection.execute("INSERT OR REPLACE INTO execution VALUES (1, ?, ?)", (revision + 1, mode))
        store._connection.executemany("INSERT OR REPLACE INTO selections VALUES (?, ?, ?, ?)", changes)
        return True


def stopped(store):
    return state(store)[1] == "stopped"
