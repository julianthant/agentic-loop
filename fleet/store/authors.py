"""Which coder session authored a head: each session's starting HEAD, and the author kept for a reviewed head."""

import re

NOW = "(julianday('now') - 2440587.5) * 86400.0"
ROUTE = re.compile(r"[^/\s]+/[^/\s]+/[^/\s]+")
COMMIT = re.compile(r"[0-9a-f]{40}")

AUTHORS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS coder_sessions (
        issue INTEGER NOT NULL, dispatch TEXT NOT NULL, route TEXT NOT NULL, started_at REAL NOT NULL, base TEXT,
        PRIMARY KEY (issue, dispatch))""",
    f"""CREATE TRIGGER IF NOT EXISTS record_first_coder_session AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN INSERT OR IGNORE INTO coder_sessions VALUES (NEW.issue, NEW.dispatch, NEW.route, {NOW}, NULL); END""",
    f"""CREATE TRIGGER IF NOT EXISTS record_next_coder_session AFTER UPDATE OF dispatch, terminal ON leases
    WHEN NEW.role = 'coder' AND (NEW.dispatch != OLD.dispatch OR NEW.terminal != OLD.terminal)
    BEGIN INSERT OR IGNORE INTO coder_sessions VALUES (NEW.issue, NEW.dispatch, NEW.route, {NOW}, NULL); END""",
    "DROP TRIGGER IF EXISTS release_coder_sessions",
    "DROP TRIGGER IF EXISTS release_review_author",
    "DROP TABLE IF EXISTS review_authors",
    """CREATE TABLE IF NOT EXISTS head_authors (
        issue INTEGER NOT NULL, "commit" TEXT NOT NULL, route TEXT NOT NULL, PRIMARY KEY (issue, "commit"))""",
    """CREATE TRIGGER IF NOT EXISTS release_head_authors AFTER DELETE ON leases WHEN OLD.role = 'reviewer'
    BEGIN DELETE FROM head_authors WHERE issue = OLD.issue; END""",
)


def create_authors(connection):
    for statement in AUTHORS_SCHEMA[:1]:
        connection.execute(statement)
    if "base" not in {row["name"] for row in connection.execute("PRAGMA table_info(coder_sessions)")}:
        connection.execute("ALTER TABLE coder_sessions ADD COLUMN base TEXT")
    for statement in AUTHORS_SCHEMA[1:]:
        connection.execute(statement)


def valid_route(route):
    return isinstance(route, str) and ROUTE.fullmatch(route) is not None


def route_models(route):
    return {route.split("/")[1]} if valid_route(route) else None


def head_author(sessions, contains):
    for session in sorted(sessions or (), key=lambda entry: entry["started_at"], reverse=True):
        inside = contains(session["base"]) if session.get("base") else None
        if inside is None:
            return None
        if not inside:
            return session["route"]
    return None


def coder_sessions(store, issue):
    return [dict(row) for row in store._connection.execute(
        "SELECT dispatch, route, started_at, base FROM coder_sessions WHERE issue = ? ORDER BY started_at, rowid",
        (issue,))]


def record_session_base(store, issue, dispatch, base):
    if base is None or COMMIT.fullmatch(base) is None:
        return False
    with store._connection:
        return store._connection.execute(
            "UPDATE coder_sessions SET base = ? WHERE issue = ? AND dispatch = ? AND base IS NULL",
            (base, issue, dispatch)).rowcount == 1


def forget_coder_sessions(store, issues):
    with store._connection:
        store._connection.executemany(
            "DELETE FROM coder_sessions WHERE issue = ? AND issue NOT IN (SELECT issue FROM leases)",
            [(issue,) for issue in issues])


def review_author(store, issue, commit):
    row = store._connection.execute(
        'SELECT route FROM head_authors WHERE issue = ? AND "commit" = ?', (issue, commit)).fetchone()
    return row["route"] if row else None


def write_head_author(store, issue, commit, route):
    store._connection.execute("INSERT OR REPLACE INTO head_authors VALUES (?, ?, ?)", (issue, commit, route))
