import json
from contextlib import contextmanager
from dataclasses import astuple, dataclass, field
from functools import cached_property
from os import environ

from fleet.config.machine import load_machine
from .questions import QuestionLeases

CREATE_LEASES = """
CREATE TABLE leases (
    issue INTEGER NOT NULL CHECK (issue > 0),
    role TEXT NOT NULL CHECK (role IN ('coder', 'reviewer', 'advisor')),
    repository TEXT NOT NULL,
    stage TEXT NOT NULL, "commit" TEXT,
    dispatch TEXT NOT NULL CHECK (length(dispatch) > 0),
    terminal TEXT NOT NULL CHECK (length(terminal) > 0),
    host TEXT NOT NULL,
    account TEXT NOT NULL,
    route TEXT NOT NULL, tier TEXT NOT NULL,
    restarts INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL, updated_at REAL NOT NULL,
    prompted_at REAL,
    PRIMARY KEY (issue, role)
)
"""

HARNESS_FRESH = 3 * 60
MANAGED_HARNESS = '{"managed":true}'


def lease_activity(harness, now, generating_cap=None):
    harness = harness or {}
    observation = harness.get("observed_at")
    observed = observation is not None and 0 <= now - observation <= HARNESS_FRESH
    if observed and (harness.get("liveness") in ("exited", "dead") or
                     harness.get("terminal_state") in ("exited", "released")):
        return "dead"
    turn = harness.get("turn")
    if turn is None:
        return "live" if observed and harness.get("liveness") == "live" else None
    if turn["phase"] == "idle":
        return "idle"
    if turn["tools"]:
        return "tool" if all(now < deadline for deadline in turn["tools"].values()) else "hung"
    if generating_cap is None:
        generating_cap = max(1, int(environ.get("FLEET_GENERATING_CAP_SECONDS", "900")))
    start = turn["at"]
    if observed and start <= (output := harness.get("output_at") or 0) <= now:
        start = output
    return "generating" if now - start < generating_cap else "stale"


def lease_occupied(harness, updated_at, now, legacy_lifetime):
    state = lease_activity(harness, now)
    return state != "dead" and (state in ("generating", "tool") or now - updated_at < legacy_lifetime)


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
    harness: dict | None = None

    @property
    def coder_models(self):
        return {route.split("/")[1] for route in (self.session.route, *self.coder_routes)}

    @property
    def latest_coder_models(self):
        *history, last = self.coder_routes or [self.session.route]
        return {last.split("/")[1]} if last in history else None


class ProjectStore(QuestionLeases):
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

    def open_lease(self, issue, role, *, repository, stage, session, commit=None, spawned_by=None, managed=False):
        self._validate_account(session)
        now = self._clock()
        with self._connection:
            result = self._connection.execute(
                """
                INSERT INTO leases (
                    issue, role, repository, stage, "commit", dispatch, terminal,
                    host, account, route, tier, started_at, updated_at, harness
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue, role) DO NOTHING
                """,
                (issue, role, repository, stage, commit, *astuple(session), now, now, MANAGED_HARNESS if managed else None),
            )
            if not result.rowcount:
                raise LeaseExists(f"Lease already exists for issue {issue} ({role}).")
            if spawned_by is not None:
                self._record_spawned(issue, session, spawned_by)

    def update_lease(self, issue, role, *, dispatch, terminal, event=None):
        if event is not None:
            with self.owned_lease(issue, role, dispatch=dispatch, terminal=terminal):
                self._record_turn(issue, role, event)
            return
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

    def _record_turn(self, issue, role, event):
        row = self._connection.execute("SELECT harness, route FROM leases WHERE issue = ? AND role = ?", (issue, role)).fetchone()
        harness = json.loads(row["harness"] or "{}")
        previous = harness.get("turn", {})
        tools = previous.get("tools", {})
        kind, now = event["kind"], self._clock()
        if kind == "tool-start":
            if event["id"] in tools:
                return
            tools[event["id"]] = now + event["timeout"]
        elif kind == "tool-end":
            if event["id"] not in tools:
                return
            tools.pop(event["id"])
        else:
            tools = {}
        turn = {"phase": "idle" if kind == "stop" else "generating", "at": now, "tools": tools}
        if tools and "interrupted_at" in previous and kind != "tool-start":
            turn["interrupted_at"] = previous["interrupted_at"]
        if "model" in event and (harness.get("model_session_id") in (None, event["session_id"])):
            lease_model = row["route"].partition("/")[2].partition("/")[0]
            if harness.get("model") in (None, lease_model) or "model_since" not in harness:
                harness["model_since"] = now
            harness["model"] = event["model"]
            harness["model_session_id"] = event["session_id"]
        self._connection.execute("""UPDATE leases SET harness = ?, updated_at = ?,
                                 prompted_at = CASE WHEN ? THEN NULL ELSE prompted_at END WHERE issue = ? AND role = ?""",
                                 (json.dumps(harness | {"turn": turn}), now, kind in ("tool-start", "tool-end"), issue, role))

    def mark_prompted(self, issue, role):
        self._change(issue, role, "prompted_at = COALESCE(prompted_at, ?)", (self._clock(),))

    def record_harness(self, lease, observation):
        self._owned_write(lease, "harness = json_patch(COALESCE(harness, '{}'), ?)", (json.dumps(observation),),
                          " AND COALESCE(json_extract(harness, '$.observed_at'), 0) <= ?", (observation["observed_at"],))

    def mark_interrupted(self, lease):
        self._owned_write(lease, "harness = json_set(harness, '$.turn.interrupted_at', json(?))", (json.dumps(self._clock()),),
                          " AND json_extract(harness, '$.turn') = json(?)",
                          (json.dumps(lease.harness["turn"]),))

    def _owned_write(self, lease, assignment, values, condition="", checks=()):
        with self._connection:
            self._connection.execute(
                f"UPDATE leases SET {assignment} WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?{condition}",
                (*values, lease.issue, lease.role, lease.session.dispatch, lease.session.terminal, *checks))

    def replace_session(self, issue, role, session, *, spawned_by=None):
        self._validate_account(session)
        with self._connection:
            if spawned_by is not None:
                self._record_spawned(issue, session, spawned_by)
            self._change(
                issue, role, "dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?, harness = NULL, "
                "tier_started_at = CASE WHEN tier != ? THEN ? ELSE tier_started_at END",
                (*astuple(session), session.tier, self._clock()),
            )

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
                   stage = 'Coding', tier_started_at = ?, updated_at = ?, prompted_at = NULL, harness = NULL
               WHERE issue = ? AND role = 'coder' AND tier = 'normal' AND host = ? AND escalations < ?""",
            (*astuple(session), now, now, issue, session.host, number),
        )
        if not result.rowcount:
            raise SessionMismatch("Only the current normal-tier coder can hand off to a new hard-tier coder.")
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

    def restart_session(self, lease, session, *, managed=False):
        self._validate_account(session)
        harness = MANAGED_HARNESS if managed else None
        with self._connection:
            result = self._connection.execute(
                """UPDATE leases SET dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?,
                       restarts = restarts + 1, updated_at = ?, prompted_at = NULL, harness = ?
                   WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ? AND restarts = ?""",
                (*astuple(session), self._clock(), harness, lease.issue, lease.role, lease.session.dispatch,
                 lease.session.terminal, lease.restarts),
            )
            return result.rowcount == 1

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

    def set_stage(self, issue, role, stage, commit):
        self._change(issue, role, 'stage = ?, "commit" = ?', (stage, commit))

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
        now = self._clock()
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            rows = self._connection.execute("""SELECT leases.issue, updated_at, harness FROM leases
                JOIN test_slots USING (issue) WHERE role = 'coder'""").fetchall()
            expired = [(row["issue"],) for row in rows if not lease_occupied(
                json.loads(row["harness"] or "null"), row["updated_at"], now, now - cutoff)]
            self._connection.executemany("DELETE FROM test_slots WHERE issue = ?", expired)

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
                "SELECT updated_at, harness FROM leases WHERE issue = ? AND role = 'coder'", (issue,)
            ).fetchone()
            now = self._clock()
            if not lease_occupied(json.loads(lease["harness"] or "null"), lease["updated_at"], now, now - cutoff):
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
        fields["harness"] = json.loads(fields["harness"]) if fields["harness"] else None
        if self._account_mismatch(fields["account"], fields["route"]):
            fields["account"] = ""
        session = LeaseSession(**{name: fields.pop(name) for name in ("dispatch", "terminal", "host", "account", "route", "tier")})
        return Lease(**fields, session=session, age_seconds=max(0, now - fields["updated_at"]), spawned=spawned)
