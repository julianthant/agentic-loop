import sqlite3
from contextlib import contextmanager

from .authors import NOW
from .errors import StoreError

LOG_SESSION = f"INSERT OR IGNORE INTO outcome_sessions VALUES (NEW.issue, NEW.dispatch, NEW.route, NEW.tier, {NOW})"
OUTCOMES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS outcome_sessions (
        issue INTEGER NOT NULL, dispatch TEXT NOT NULL, route TEXT NOT NULL, tier TEXT, started_at REAL NOT NULL,
        PRIMARY KEY (issue, dispatch))""",
    """CREATE TABLE IF NOT EXISTS ticket_outcomes (
        repository TEXT NOT NULL, issue INTEGER NOT NULL, ci_rounds INTEGER NOT NULL DEFAULT 0,
        kind TEXT, skills TEXT, closed_at REAL, merged INTEGER,
        PRIMARY KEY (repository, issue))""",
    f"""CREATE TRIGGER IF NOT EXISTS log_first_outcome_session AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN {LOG_SESSION}; END""",
    f"""CREATE TRIGGER IF NOT EXISTS log_next_outcome_session AFTER UPDATE OF dispatch, terminal ON leases
    WHEN NEW.role = 'coder' AND (NEW.dispatch != OLD.dispatch OR NEW.terminal != OLD.terminal)
    BEGIN {LOG_SESSION}; END""",
    """CREATE TRIGGER IF NOT EXISTS count_red_ci_rounds AFTER UPDATE OF ci_rounds ON tickets
    WHEN NEW.ci_rounds > OLD.ci_rounds
    BEGIN
        INSERT OR IGNORE INTO ticket_outcomes (repository, issue) VALUES (NEW.repository, NEW.issue);
        UPDATE ticket_outcomes SET ci_rounds = ci_rounds + NEW.ci_rounds - OLD.ci_rounds
        WHERE repository = NEW.repository AND issue = NEW.issue;
    END""",
    """INSERT OR IGNORE INTO outcome_sessions
    SELECT session.issue, session.dispatch, session.route,
        coalesce((SELECT tier FROM leases WHERE issue = session.issue AND role = 'coder'),
                 (SELECT tier FROM tickets WHERE issue = session.issue)),
        session.started_at
    FROM coder_sessions AS session""",
    """INSERT OR IGNORE INTO ticket_outcomes (repository, issue, ci_rounds)
    SELECT repository, issue, ci_rounds FROM tickets WHERE ci_rounds > 0""",
)
RECORD_CLOSE = f"""INSERT INTO ticket_outcomes (repository, issue, kind, skills, closed_at, merged)
    VALUES (?, ?, ?, ?, {NOW}, ?)
    ON CONFLICT (repository, issue) DO UPDATE SET kind = excluded.kind, skills = excluded.skills, merged = excluded.merged,
        closed_at = CASE WHEN closed_at IS NULL OR closed_at < (
            SELECT max(started_at) FROM outcome_sessions WHERE issue = excluded.issue
        ) THEN excluded.closed_at ELSE closed_at END"""
CLOSED = """SELECT outcome.issue, outcome.kind, outcome.skills, outcome.ci_rounds, outcome.closed_at, outcome.merged,
        min(session.started_at) AS started_at, count(*) AS sessions
    FROM ticket_outcomes AS outcome JOIN outcome_sessions AS session ON session.issue = outcome.issue
    WHERE outcome.repository = ? AND outcome.closed_at >= ?
    GROUP BY outcome.issue HAVING outcome.closed_at >= max(session.started_at)
    ORDER BY outcome.closed_at, outcome.issue"""
SESSIONS = """SELECT issue, route, tier FROM outcome_sessions
    WHERE issue IN (SELECT issue FROM ticket_outcomes WHERE repository = ? AND closed_at >= ?)
    ORDER BY issue, started_at, rowid"""


def create_outcomes(connection):
    for statement in OUTCOMES_SCHEMA:
        connection.execute(statement)


def due_closes(store, repo, landed):
    if not landed:
        return []
    with _store_errors():
        last = dict(store._connection.execute("SELECT issue, max(started_at) FROM outcome_sessions GROUP BY issue").fetchall())
        recorded = {row["issue"]: row for row in store._connection.execute(
            "SELECT issue, closed_at, merged FROM ticket_outcomes WHERE repository = ?", (repo,))}
    return [issue for issue, merged in landed.items()
            if issue in last and _due(recorded.get(issue), last[issue], merged)]


def _due(recorded, last_start, merged):
    return (recorded is None or recorded["closed_at"] is None or recorded["closed_at"] < last_start
            or merged and not recorded["merged"])


def record_closes(store, repo, closes):
    if not closes:
        return
    with _store_errors(), store._transaction(immediate=True):
        store._connection.executemany(RECORD_CLOSE, [(repo, issue, kind, skills, int(merged))
                                                    for issue, kind, skills, merged in closes])


@contextmanager
def _store_errors():
    try:
        yield
    except sqlite3.Error as error:
        raise StoreError(f"Outcome record error: {error}") from error


def closed_outcomes(store, repo, since):
    rows = store._connection.execute(CLOSED, (repo, since)).fetchall()
    reviewed = {row["issue"]: row for row in store._connection.execute(
        "SELECT issue, count(*) AS reviews, sum(verdict = 'FIX') AS fixes FROM verdicts WHERE repository = ? GROUP BY issue",
        (repo,))}
    sessions = {}
    for session in store._connection.execute(SESSIONS, (repo, since)):
        sessions.setdefault(session["issue"], []).append(session)
    return [_outcome(row, sessions[row["issue"]], reviewed.get(row["issue"])) for row in rows]


def _outcome(row, sessions, reviewed):
    tiers = [session["tier"] for session in sessions if session["tier"]]
    return {
        "issue": row["issue"], "tier": tiers[-1] if tiers else None, "kind": row["kind"], "skills": row["skills"],
        "routes": list(dict.fromkeys(session["route"] for session in sessions)), "route": sessions[-1]["route"],
        "sessions": row["sessions"], "ci_rounds": row["ci_rounds"],
        "fix_verdicts": reviewed["fixes"] if reviewed else 0, "reviews": reviewed["reviews"] if reviewed else 0,
        "started_at": row["started_at"], "closed_at": row["closed_at"], "merged": bool(row["merged"]),
    }
