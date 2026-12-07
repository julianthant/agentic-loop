import json
from contextlib import contextmanager
from dataclasses import astuple, dataclass, field
from functools import cached_property

from fleet.config.machine import load_machine


CREATE_LEASES = """
CREATE TABLE leases (
    issue INTEGER NOT NULL CHECK (issue > 0),
    role TEXT NOT NULL CHECK (role IN ('coder', 'reviewer', 'advisor')),
    repository TEXT NOT NULL,
    stage TEXT NOT NULL,
    "commit" TEXT,
    dispatch TEXT NOT NULL CHECK (length(dispatch) > 0),
    terminal TEXT NOT NULL CHECK (length(terminal) > 0),
    host TEXT NOT NULL,
    account TEXT NOT NULL,
    route TEXT NOT NULL,
    tier TEXT NOT NULL,
    restarts INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    prompted_at REAL,
    PRIMARY KEY (issue, role)
)
"""

SPAWNED_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS spawned (
        issue INTEGER NOT NULL,
        dispatch TEXT NOT NULL,
        terminal TEXT NOT NULL,
        host TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (issue, dispatch)
    )""",
    """CREATE TRIGGER IF NOT EXISTS lease_handover AFTER UPDATE OF dispatch ON leases
    WHEN OLD.dispatch != NEW.dispatch
    BEGIN
        INSERT OR IGNORE INTO spawned (issue, dispatch, terminal, host, done)
        SELECT OLD.issue, OLD.dispatch, OLD.terminal, OLD.host, 1 WHERE OLD.role = 'coder';
        UPDATE spawned SET done = 1 WHERE issue = OLD.issue AND dispatch = OLD.dispatch;
    END""",
    """CREATE TRIGGER IF NOT EXISTS lease_release AFTER DELETE ON leases
    BEGIN
        UPDATE spawned SET done = 1 WHERE issue = OLD.issue AND dispatch = OLD.dispatch;
        DELETE FROM spawned WHERE issue = OLD.issue AND OLD.role = 'coder';
    END""",
)


TEST_SLOTS_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS test_slots (
        issue INTEGER PRIMARY KEY,
        taken_at REAL NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS delete_coder_test_slot AFTER DELETE ON leases
    WHEN OLD.role = 'coder'
    BEGIN
        DELETE FROM test_slots WHERE issue = OLD.issue;
    END""",
    """CREATE TRIGGER IF NOT EXISTS replace_coder_test_slot AFTER UPDATE OF dispatch, terminal ON leases
    WHEN OLD.role = 'coder' AND (OLD.dispatch != NEW.dispatch OR OLD.terminal != NEW.terminal)
    BEGIN
        DELETE FROM test_slots WHERE issue = OLD.issue;
    END""",
)

BACKSTOP_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS backstop (
        issue INTEGER NOT NULL,
        tier TEXT NOT NULL,
        state TEXT NOT NULL,
        PRIMARY KEY (issue, tier)
    )""",
    """CREATE TRIGGER IF NOT EXISTS delete_coder_backstop AFTER DELETE ON leases
    WHEN OLD.role = 'coder'
    BEGIN
        DELETE FROM backstop WHERE issue = OLD.issue;
    END""",
)

CODER_ROUTES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS coder_routes (
        issue INTEGER NOT NULL, route TEXT NOT NULL, PRIMARY KEY (issue, route))""",
    """CREATE TRIGGER IF NOT EXISTS record_first_coder_route AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN INSERT OR IGNORE INTO coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS record_next_coder_route AFTER UPDATE OF route ON leases
    WHEN NEW.role = 'coder' AND NEW.route != OLD.route
    BEGIN INSERT OR IGNORE INTO coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TABLE IF NOT EXISTS confirmed_coder_routes (issue INTEGER PRIMARY KEY, route TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS confirm_first_coder_route AFTER INSERT ON leases WHEN NEW.role = 'coder'
    BEGIN INSERT OR REPLACE INTO confirmed_coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS confirm_next_coder_route AFTER UPDATE OF dispatch, terminal ON leases
    WHEN NEW.role = 'coder' AND (NEW.dispatch != OLD.dispatch OR NEW.terminal != OLD.terminal)
    BEGIN INSERT OR REPLACE INTO confirmed_coder_routes VALUES (NEW.issue, NEW.route); END""",
    """CREATE TRIGGER IF NOT EXISTS release_confirmed_coder_route AFTER DELETE ON leases WHEN OLD.role = 'coder'
    BEGIN DELETE FROM confirmed_coder_routes WHERE issue = OLD.issue; END""",
    """CREATE TABLE IF NOT EXISTS coder_sessions (
        issue INTEGER NOT NULL, dispatch TEXT NOT NULL, route TEXT NOT NULL, started_at REAL NOT NULL,
        PRIMARY KEY (issue, dispatch))""",
    """CREATE TRIGGER IF NOT EXISTS release_coder_sessions AFTER DELETE ON leases WHEN OLD.role = 'coder'
    BEGIN DELETE FROM coder_sessions WHERE issue = OLD.issue; END""",
    """CREATE TABLE IF NOT EXISTS review_authors (
        issue INTEGER PRIMARY KEY, "commit" TEXT NOT NULL, route TEXT NOT NULL)""",
    """CREATE TRIGGER IF NOT EXISTS release_review_author AFTER DELETE ON leases WHEN OLD.role = 'reviewer'
    BEGIN DELETE FROM review_authors WHERE issue = OLD.issue; END""",
)


class StoreError(RuntimeError):
    pass


class LeaseExists(StoreError):
    pass


class LeaseNotFound(StoreError):
    pass


class SessionMismatch(StoreError):
    pass


class AccountAgentMismatch(SessionMismatch):
    pass


@dataclass(frozen=True)
class LeaseSession:
    dispatch: str
    terminal: str
    host: str
    account: str
    route: str
    tier: str


@dataclass(frozen=True)
class Lease:
    issue: int
    role: str
    repository: str
    stage: str
    commit: str | None
    session: LeaseSession
    restarts: int
    started_at: float
    updated_at: float
    prompted_at: float | None
    age_seconds: float
    spawned: list[dict] = field(default_factory=list)
    escalations: int = 0
    escalation_reason: str | None = None
    escalated_at: float | None = None
    tier_started_at: float | None = None
    coder_routes: list[str] = field(default_factory=list)

    @property
    def coder_models(self):
        return {route.split("/")[1] for route in (self.session.route, *self.coder_routes)}

    @property
    def started_route(self):
        *history, last = self.coder_routes or [self.session.route]
        return last if last in history else None

    @property
    def latest_coder_models(self):
        return route_models(self.started_route)

    def head_author(self, sessions, committed_at):
        sessions = sorted(sessions or (), key=lambda entry: entry["started_at"])
        if not sessions or committed_at is None:
            return self.started_route
        started = [entry for entry in sessions if entry["started_at"] <= committed_at]
        return (started[-1] if started else sessions[0])["route"]


def route_models(route):
    return {route.split("/")[1]} if route else None


class ProjectStore:
    def __init__(self, connection, clock, *, accounts=None):
        self._connection = connection
        self._clock = clock
        self._configured_accounts = accounts

    @cached_property
    def _accounts(self):
        return load_machine()["accounts"] if self._configured_accounts is None else self._configured_accounts

    def _account_mismatch(self, account, route):
        if not account:
            return False
        entry = self._accounts.get(account)
        return isinstance(entry, dict) and entry.get("agent") != route.partition("/")[0]

    def _validate_account(self, session):
        if self._account_mismatch(session.account, session.route):
            raise AccountAgentMismatch("The account belongs to a different agent than the lease route.")

    @contextmanager
    def owned_lease(self, issue, role, *, dispatch, terminal):
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                'SELECT dispatch, terminal, "commit" FROM leases WHERE issue = ? AND role = ?', (issue, role)
            ).fetchone()
            if row is None:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            if (row["dispatch"], row["terminal"]) != (dispatch, terminal):
                raise SessionMismatch(f"Current session does not own the lease for issue {issue} ({role}).")
            yield row["commit"]

    def open_lease(self, issue, role, *, repository, stage, session, commit=None, spawned_by=None,
                   author_route=None):
        self._validate_account(session)
        now = self._clock()
        with self._connection:
            result = self._connection.execute(
                """
                INSERT INTO leases (
                    issue, role, repository, stage, "commit", dispatch, terminal,
                    host, account, route, tier, started_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue, role) DO NOTHING
                """,
                (issue, role, repository, stage, commit, *astuple(session), now, now),
            )
            if not result.rowcount:
                raise LeaseExists(f"Lease already exists for issue {issue} ({role}).")
            self._record_author(issue, role, commit, author_route)
            if spawned_by is not None:
                self._record_spawned(issue, session, spawned_by)
            self._record_coder_session(issue, role)

    def update_lease(self, issue, role, *, dispatch, terminal):
        with self._connection:
            result = self._connection.execute(
                """
                UPDATE leases SET updated_at = ?, prompted_at = NULL
                WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
                """,
                (self._clock(), issue, role, dispatch, terminal),
            )
            if result.rowcount:
                return
            if not self._connection.execute(
                "SELECT 1 FROM leases WHERE issue = ? AND role = ?", (issue, role)
            ).fetchone():
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            raise SessionMismatch(f"Current session does not own the lease for issue {issue} ({role}).")

    def mark_prompted(self, issue, role):
        self._change(issue, role, "prompted_at = COALESCE(prompted_at, ?)", (self._clock(),))

    def replace_session(self, issue, role, session, *, spawned_by=None):
        self._validate_account(session)
        with self._connection:
            if spawned_by is not None:
                self._record_spawned(issue, session, spawned_by)
            self._change(
                issue, role, "dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?, "
                "tier_started_at = CASE WHEN tier != ? THEN ? ELSE tier_started_at END",
                (*astuple(session), session.tier, self._clock()),
            )
            self._record_coder_session(issue, role)

    def record_escalation(self, issue, number, reason):
        self._connection.execute(
            """UPDATE leases SET escalations = ?, escalation_reason = ?, escalated_at = ?
               WHERE issue = ? AND role = 'coder' AND escalations < ?""",
            (number, reason, self._clock(), issue, number),
        )

    def promote_coder(self, issue, session, number, reason):
        self._validate_account(session)
        now = self._clock()
        result = self._connection.execute(
            """UPDATE leases SET dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?,
                   stage = 'Coding', tier_started_at = ?, updated_at = ?, prompted_at = NULL
               WHERE issue = ? AND role = 'coder' AND tier = 'normal' AND host = ? AND escalations < ?""",
            (*astuple(session), now, now, issue, session.host, number),
        )
        if not result.rowcount:
            raise SessionMismatch("Only the current normal-tier coder can hand off to a new hard-tier coder.")
        self._record_coder_session(issue, "coder")
        self.record_escalation(issue, number, reason)

    def backstop(self, issue, tier):
        row = self._connection.execute(
            "SELECT state FROM backstop WHERE issue = ? AND tier = ?", (issue, tier)
        ).fetchone()
        return json.loads(row["state"]) if row else {}

    def save_backstop(self, lease, state):
        with self._connection:
            self._connection.execute(
                """INSERT INTO backstop (issue, tier, state)
                   SELECT issue, tier, ? FROM leases WHERE issue = ? AND role = 'coder' AND tier = ?
                       AND dispatch = ? AND terminal = ? AND escalations = ?
                   ON CONFLICT (issue, tier) DO UPDATE SET state = excluded.state""",
                (json.dumps(state), lease.issue, lease.session.tier, lease.session.dispatch,
                 lease.session.terminal, lease.escalations),
            )

    def restart_session(self, lease, session):
        self._validate_account(session)
        with self._connection:
            result = self._connection.execute(
                """UPDATE leases SET dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?,
                       restarts = restarts + 1, updated_at = ?, prompted_at = NULL
                   WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ? AND restarts = ?""",
                (*astuple(session), self._clock(), lease.issue, lease.role, lease.session.dispatch,
                 lease.session.terminal, lease.restarts),
            )
            if result.rowcount == 1:
                self._record_coder_session(lease.issue, lease.role)
            return result.rowcount == 1

    def coder_sessions(self, issue):
        return [dict(row) for row in self._connection.execute(
            "SELECT route, started_at FROM coder_sessions WHERE issue = ? ORDER BY started_at, rowid", (issue,))]

    def review_author(self, issue, commit):
        row = self._connection.execute(
            'SELECT route FROM review_authors WHERE issue = ? AND "commit" = ?', (issue, commit)).fetchone()
        return row["route"] if row else None

    def _record_author(self, issue, role, commit, route):
        if role == "reviewer" and commit and route:
            self._connection.execute("INSERT OR REPLACE INTO review_authors VALUES (?, ?, ?)", (issue, commit, route))

    def _record_coder_session(self, issue, role):
        if role == "coder":
            self._connection.execute(
                """INSERT OR IGNORE INTO coder_sessions
                   SELECT issue, dispatch, route, ? FROM leases WHERE issue = ? AND role = 'coder'""",
                (self._clock(), issue),
            )

    def _record_spawned(self, issue, session, owner):
        self._connection.execute(
            """INSERT INTO spawned (issue, dispatch, terminal, host)
            SELECT issue, ?, ?, ? FROM leases WHERE issue = ? AND role = 'coder' AND dispatch = ? AND terminal = ?
            ON CONFLICT(issue, dispatch) DO NOTHING""",
            (session.dispatch, session.terminal, session.host, issue, owner["dispatch"], owner["terminal"]),
        )
        coder = self._connection.execute(
            "SELECT dispatch, terminal FROM leases WHERE issue = ? AND role = 'coder'", (issue,),
        ).fetchone()
        if coder is None or tuple(coder) != (owner["dispatch"], owner["terminal"]):
            raise SessionMismatch(f"Current session does not own the coder lease for issue {issue}.")

    def set_stage(self, issue, role, stage, commit, author_route=None):
        with self._connection:
            self._change(issue, role, 'stage = ?, "commit" = ?', (stage, commit))
            self._record_author(issue, role, commit, author_route)

    def raise_restarts(self, issue, role, *, previously):
        self._change(
            issue, role, "restarts = CASE WHEN restarts = ? THEN restarts + 1 ELSE restarts END",
            (previously,),
        )

    def delete_lease(self, issue, role, *, session=None):
        match = "issue = ? AND role = ?"
        values = (issue, role)
        if session is not None:
            match += " AND dispatch = ? AND terminal = ?"
            values += (session.dispatch, session.terminal)
        with self._connection:
            return self._connection.execute(f"DELETE FROM leases WHERE {match}", values).rowcount == 1

    def expire_test_slots(self, cutoff):
        with self._connection:
            self._connection.execute(
                """DELETE FROM test_slots WHERE issue IN (
                    SELECT issue FROM leases WHERE role = 'coder' AND updated_at <= ?
                )""",
                (cutoff,),
            )

    def list_test_slots(self):
        return [dict(row) for row in self._connection.execute(
            """SELECT repository, leases.issue, taken_at FROM test_slots
            JOIN leases ON leases.issue = test_slots.issue AND role = 'coder'
            ORDER BY taken_at, leases.issue"""
        )]

    def change_test_slot(self, issue, *, action, owner, capacity, cutoff):
        with self.owned_lease(issue, "coder", **owner):
            if action == "release":
                self._connection.execute("DELETE FROM test_slots WHERE issue = ?", (issue,))
                return True
            lease = self._connection.execute(
                "SELECT updated_at FROM leases WHERE issue = ? AND role = 'coder'", (issue,)
            ).fetchone()
            if lease["updated_at"] <= cutoff:
                raise SessionMismatch("The coder lease has expired.")
            existing = self._connection.execute("SELECT 1 FROM test_slots WHERE issue = ?", (issue,)).fetchone()
            if capacity:
                self._connection.execute(
                    "INSERT OR IGNORE INTO test_slots (issue, taken_at) VALUES (?, ?)", (issue, self._clock())
                )
            return capacity or existing is not None

    def list_leases(self):
        rows = self._connection.execute(
            """SELECT leases.*, CASE WHEN role = 'coder' THEN (
                   SELECT json_group_array(route) FROM (
                       SELECT route, 0 AS confirmed FROM coder_routes WHERE issue = leases.issue
                       UNION ALL SELECT route, 1 FROM confirmed_coder_routes WHERE issue = leases.issue
                       ORDER BY confirmed, route
                   )) ELSE '[]' END AS coder_routes
               FROM leases ORDER BY issue, role"""
        ).fetchall()
        spawned = {}
        for row in self._connection.execute("SELECT * FROM spawned ORDER BY rowid"):
            issue, dispatch, terminal, host, done = row
            spawned.setdefault(issue, []).append(
                {"dispatch": dispatch, "terminal": terminal, "host": host, "done": bool(done)}
            )
        now = self._clock()
        return [self._lease(row, now, spawned.get(row["issue"], []) if row["role"] == "coder" else []) for row in rows]

    def _change(self, issue, role, assignment, values):
        with self._connection:
            result = self._connection.execute(
                f"UPDATE leases SET {assignment} WHERE issue = ? AND role = ?", (*values, issue, role)
            )
            if not result.rowcount:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")


    def _lease(self, row, now, spawned):
        fields = dict(row)
        fields["coder_routes"] = json.loads(fields["coder_routes"])
        if self._account_mismatch(fields["account"], fields["route"]):
            fields["account"] = ""
        session = LeaseSession(**{
            name: fields.pop(name) for name in ("dispatch", "terminal", "host", "account", "route", "tier")
        })
        return Lease(**fields, session=session, age_seconds=max(0, now - fields["updated_at"]), spawned=spawned)
