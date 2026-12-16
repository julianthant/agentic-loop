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
    """CREATE TABLE IF NOT EXISTS base_recoveries (
        issue INTEGER NOT NULL, dispatch TEXT NOT NULL, base TEXT NOT NULL, "commit" TEXT NOT NULL,
        proof TEXT NOT NULL, evidence TEXT NOT NULL, recovered_at REAL NOT NULL, PRIMARY KEY (issue, dispatch))""",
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


def legacy_coder_models(routes, session_route):
    return route_models((routes or [session_route])[-1])


def head_session(sessions, contains):
    sessions = list(sessions or ())
    if not sessions or not all(entry.get("base") for entry in sessions):
        return None
    inside = [contains(entry["base"]) for entry in sessions]
    lacking = inside.index(True) if True in inside else len(inside)
    if None in inside or lacking == 0 or any(not result for result in inside[lacking:]):
        return None
    return lacking - 1


def head_author(sessions, contains):
    sessions = list(sessions or ())
    author = head_session(sessions, contains)
    return None if author is None else sessions[author]["route"]


def history_gap(sessions, contains):
    sessions = list(sessions or ())
    if not sessions:
        return "no coder session is recorded"
    total = len(sessions)
    if missing := [str(number) for number, entry in enumerate(sessions, 1) if not entry.get("base")]:
        few = len(missing) == 1
        return (f"coder session{'' if few else 's'} {', '.join(missing)} of {total} "
                f"{'has' if few else 'have'} no recorded starting commit")
    inside = [contains(entry["base"]) for entry in sessions]
    if None in inside:
        return f"Git cannot compare the starting commit of coder session {inside.index(None) + 1} of {total}"
    if inside[0]:
        return f"coder session 1 of {total} already started from this commit"
    lacking = inside.index(True) if True in inside else total
    if False in inside[lacking:]:
        return (f"coder session {inside.index(False, lacking) + 1} of {total} started without a commit that an "
                "earlier session already had")
    return None


def coder_sessions(store, issue):
    return [dict(row) for row in store._connection.execute(
        "SELECT dispatch, route, started_at, base FROM coder_sessions WHERE issue = ? ORDER BY rowid",
        (issue,))]


def record_session_base(store, issue, dispatch, base):
    if base is None or COMMIT.fullmatch(base) is None:
        return False
    with store._transaction():
        return store._connection.execute(
            "UPDATE coder_sessions SET base = ? WHERE issue = ? AND dispatch = ? AND base IS NULL",
            (base, issue, dispatch)).rowcount == 1


def forget_coder_sessions(store, issues):
    with store._connection:
        store._connection.executemany(
            "DELETE FROM coder_sessions WHERE issue = ? AND issue NOT IN (SELECT issue FROM leases)",
            [(issue,) for issue in issues])


def session_issues(store):
    return {row["issue"] for row in store._connection.execute("SELECT DISTINCT issue FROM coder_sessions")}


def review_author(store, issue, commit):
    row = store._connection.execute(
        'SELECT route FROM head_authors WHERE issue = ? AND "commit" = ?', (issue, commit)).fetchone()
    return row["route"] if row else None


def reviewer_exclusions(store, issue, commit, coder):
    if not commit:
        return None
    sessions = coder_sessions(store, issue)
    if sessions:
        author = review_author(store, issue, commit)
        if author is None or author != sessions[0]["base"]:
            return route_models(author)
    return legacy_coder_models(coder.coder_routes, coder.session.route) if coder else None


class AuthorMismatch(Exception):
    pass


def write_head_author(store, issue, commit, route):
    if COMMIT.fullmatch(route):
        sessions = coder_sessions(store, issue)
        if not sessions or sessions[0]["base"] != route:
            raise AuthorMismatch("The legacy base must match the oldest recorded coder session")
    store._connection.execute("INSERT INTO head_authors VALUES (?, ?, ?) ON CONFLICT DO NOTHING", (issue, commit, route))
    if (recorded := review_author(store, issue, commit)) != route:
        raise AuthorMismatch(f"{commit[:7]} is already recorded as authored by {recorded}")


def stage_reviewed_head(store, issue, stage, commit, route, previously=None):
    if route is not None:
        write_head_author(store, issue, commit, route)
    elif coder_sessions(store, issue):
        raise AuthorMismatch("Recorded coder sessions require an author for the reviewed head")
    store._connection.execute(
        'UPDATE leases SET stage = ?, "commit" = ?, updated_at = ?, prompted_at = NULL, '
        "restarts = CASE WHEN restarts = ? THEN restarts + 1 ELSE restarts END WHERE issue = ? AND role = ?",
        (stage, commit, store._clock(), previously, issue, "reviewer"))
