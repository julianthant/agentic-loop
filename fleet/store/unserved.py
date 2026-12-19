from collections import defaultdict

UNSERVED_HOLD = 24 * 60 * 60
_COLUMNS = "host, agent, account, model, session_model, repository, issue, role, at, until"


def create(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS unserved_models (
        host TEXT NOT NULL, agent TEXT NOT NULL, account TEXT NOT NULL, model TEXT NOT NULL,
        session_model TEXT NOT NULL, repository TEXT NOT NULL, issue INTEGER NOT NULL, role TEXT NOT NULL,
        at REAL NOT NULL, until REAL NOT NULL, PRIMARY KEY (host, agent, account, model))""")


def record(connection, key, model, *, served, repository, issue, role, at):
    create(connection)
    connection.execute(
        f"INSERT OR REPLACE INTO unserved_models ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key.host, key.agent, key.account, model, served, repository, issue, role, at, at + UNSERVED_HOLD))


def clear(connection, key, model):
    create(connection)
    return connection.execute("DELETE FROM unserved_models WHERE (host, agent, account, model) = (?, ?, ?, ?)",
                              (key.host, key.agent, key.account, model)).rowcount > 0


def listed(connection, now):
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'unserved_models'").fetchone():
        return []
    rows = connection.execute(f"SELECT {_COLUMNS} FROM unserved_models WHERE until > ? ORDER BY host, agent, account, model",
                              (now,)).fetchall()
    return [dict(zip(_COLUMNS.split(", "), tuple(row))) for row in rows]


def active(connection, now):
    models = defaultdict(tuple)
    for row in listed(connection, now):
        models[row["host"], row["agent"], row["account"]] += (row["model"],)
    return models
