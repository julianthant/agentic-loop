"""Which coder session authored a head: sessions by start time, and the author kept for a reviewed head."""

NOW = "(julianday('now') - 2440587.5) * 86400.0"

AUTHORS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS coder_sessions (
        issue INTEGER NOT NULL, dispatch TEXT NOT NULL, route TEXT NOT NULL, started_at REAL NOT NULL,
        PRIMARY KEY (issue, dispatch))""",
    f"""CREATE TRIGGER IF NOT EXISTS record_first_coder_session AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN INSERT OR IGNORE INTO coder_sessions VALUES (NEW.issue, NEW.dispatch, NEW.route, {NOW}); END""",
    f"""CREATE TRIGGER IF NOT EXISTS record_next_coder_session AFTER UPDATE OF dispatch, terminal ON leases
    WHEN NEW.role = 'coder' AND (NEW.dispatch != OLD.dispatch OR NEW.terminal != OLD.terminal)
    BEGIN INSERT OR IGNORE INTO coder_sessions VALUES (NEW.issue, NEW.dispatch, NEW.route, {NOW}); END""",
    """CREATE TRIGGER IF NOT EXISTS release_coder_sessions AFTER DELETE ON leases WHEN OLD.role = 'coder'
    BEGIN DELETE FROM coder_sessions WHERE issue = OLD.issue; END""",
    """CREATE TABLE IF NOT EXISTS review_authors (
        issue INTEGER PRIMARY KEY, "commit" TEXT NOT NULL, route TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS release_review_author AFTER DELETE ON leases WHEN OLD.role = 'reviewer'
    BEGIN DELETE FROM review_authors WHERE issue = OLD.issue; END""",
    """INSERT OR IGNORE INTO coder_sessions
       SELECT leases.issue, dispatch, confirmed.route, started_at
       FROM leases JOIN confirmed_coder_routes AS confirmed ON confirmed.issue = leases.issue
       WHERE role = 'coder' AND leases.issue NOT IN (SELECT issue FROM coder_sessions)""",
)


def route_models(route):
    return {route.split("/")[1]} if route else None


def started_route(coder):
    *history, last = coder.coder_routes or [coder.session.route]
    return last if last in history else None


def head_author(coder, sessions, committed_at):
    sessions = sorted(sessions or (), key=lambda entry: entry["started_at"])
    if not sessions or committed_at is None:
        return started_route(coder)
    started = [entry for entry in sessions if entry["started_at"] <= committed_at]
    return (started[-1] if started else sessions[0])["route"]


def coder_sessions(store, issue):
    return [dict(row) for row in store._connection.execute(
        "SELECT route, started_at FROM coder_sessions WHERE issue = ? ORDER BY started_at, rowid", (issue,))]


def review_author(store, issue, commit):
    row = store._connection.execute(
        'SELECT route FROM review_authors WHERE issue = ? AND "commit" = ?', (issue, commit)).fetchone()
    return row["route"] if row else None


def record_review_author(store, issue, commit, route):
    with store._connection:
        store._connection.execute("INSERT OR REPLACE INTO review_authors VALUES (?, ?, ?)", (issue, commit, route))
