import json
from contextlib import contextmanager
from dataclasses import astuple, replace
from functools import cached_property

from fleet.config.machine import load_machine

from . import events, submissions, ticket_groups
from .activity import next_turn
from .answer_prompts import WAKE, AnswerPrompts
from .askers import asker_seat
from .authors import record_session_base
from .columns import known
from .conflicts import ConflictRounds
from .lease_rows import AccountAgentMismatch, Lease, LeaseExists, LeaseNotFound, LeaseSession, SessionMismatch
from .questions import QuestionLeases
from .tickets import TicketRounds

CREATE_LEASES = """CREATE TABLE leases (
    issue INTEGER NOT NULL CHECK (issue > 0),
    role TEXT NOT NULL CHECK (role IN ('coder', 'reviewer', 'advisor')),
    repository TEXT NOT NULL,
    stage TEXT NOT NULL, "commit" TEXT,
    dispatch TEXT NOT NULL CHECK (length(dispatch) > 0),
    terminal TEXT NOT NULL CHECK (length(terminal) > 0),
    host TEXT NOT NULL, account TEXT NOT NULL,
    route TEXT NOT NULL, tier TEXT NOT NULL,
    restarts INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL, updated_at REAL NOT NULL, prompted_at REAL,
    PRIMARY KEY (issue, role)
)
"""

MANAGED_HARNESS = '{"managed":true}'


class ProjectStore(QuestionLeases, TicketRounds, ConflictRounds, AnswerPrompts):
    def __init__(self, connection, clock, *, accounts=None):
        self._connection = connection
        self._clock = clock
        self._configured_accounts = accounts
        self._open = False

    def asker_seat(self, asker):
        return asker_seat(self._connection, asker)

    @contextmanager
    def _transaction(self, *, immediate=False):
        if self._open:
            yield
            return
        self._open = True
        try:
            with self._connection:
                if immediate and not self._connection.in_transaction:
                    self._connection.execute("BEGIN IMMEDIATE")
                yield
        finally:
            self._open = False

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
        with self._transaction(immediate=True):
            row = self._connection.execute(
                'SELECT dispatch, terminal, "commit" FROM leases WHERE issue = ? AND role = ?', (issue, role)
            ).fetchone()
            if row is None:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            if (row["dispatch"], row["terminal"]) != (dispatch, terminal):
                raise SessionMismatch(f"Current session does not own the lease for issue {issue} ({role}).")
            yield row["commit"]

    def _write_event(self, issue, role, session, log):
        if log is not None:
            events.write(self._connection, self._clock(), issue, role, session, log)

    def open_lease(self, issue, role, *, repository, stage, session, commit=None, spawned_by=None, managed=False,
                   log=None, same_model_fallback=False, base=None):
        self._validate_account(session)
        now = self._clock()
        with self._transaction(immediate=True):
            ticket_groups.require_leader(self, issue)
            result = self._connection.execute(
                """
                INSERT INTO leases (
                    issue, role, repository, stage, "commit", dispatch, terminal,
                    host, account, route, tier, started_at, updated_at, harness, same_model_fallback
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issue, role) DO NOTHING
                """,
                (issue, role, repository, stage, commit, *astuple(session), now, now,
                 MANAGED_HARNESS if managed else None, same_model_fallback),
            )
            if not result.rowcount:
                raise LeaseExists(f"Lease already exists for issue {issue} ({role}).")
            if role == "coder":
                self.clear_blocked_handoff(repository, issue)
                if base is not None and not record_session_base(self, issue, session.dispatch, base):
                    raise SessionMismatch("could not record the coder's starting commit")
            if spawned_by is not None:
                self._record_spawned(issue, session, spawned_by)
            self._write_event(issue, role, session, log)

    def update_lease(self, issue, role, *, dispatch, terminal, event=None):
        if event is not None:
            return self.update_lifecycle(issue, role, dispatch, terminal, event)
        with self._transaction():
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
        session = event.get("session_id")
        lead = harness.get("model_session_id")
        kind, now = event["kind"], self._clock()
        if kind == "nested-tool" or (session and lead and session != lead):
            if kind in ("nested-tool", "tool-start", "tool-end"):
                harness["turn"] = {"tools": {}} | previous | {"phase": "generating", "at": now}
                self._change(issue, role, "harness = ?, updated_at = ?, prompted_at = NULL", (json.dumps(harness), now))
            return
        if previous.get("tools") and session != previous.get("session_id", lead) and kind.startswith("tool-"):
            return
        ended = harness.get("ended_tools", [])
        turn, recent = next_turn(previous, event, now, ended)
        if recent != ended:
            harness["ended_tools"] = recent
        if turn is None:
            if recent != ended:
                self._connection.execute("UPDATE leases SET harness = ? WHERE issue = ? AND role = ?",
                                         (json.dumps(harness), issue, role))
            return
        if role == "coder":
            self._connection.execute("UPDATE answer_wakes SET active = 0 WHERE issue = ? AND state != 'pending'", (issue,))
        if turn["tools"]:
            turn["session_id"] = session
        if session:
            harness["model_session_id"] = session
        if "model" in event:
            lease_model = row["route"].partition("/")[2].partition("/")[0]
            if harness.get("model") in (None, lease_model) or "model_since" not in harness:
                harness["model_since"] = now
            harness.update({key: event[key] for key in ("model", "context_tokens") if key in event})
        self._connection.execute("""UPDATE leases SET harness = ?, updated_at = ?,
                                 prompted_at = CASE WHEN ? THEN NULL ELSE prompted_at END WHERE issue = ? AND role = ?""",
                                 (json.dumps(harness | {"turn": turn}), now, kind in ("tool-start", "tool-end"), issue, role))

    def mark_prompted(self, issue, role):
        self._change(issue, role, "prompted_at = COALESCE(prompted_at, ?)", (self._clock(),))

    def record_harness(self, lease, observation):
        self._owned_write(lease, "harness = json_patch(COALESCE(harness, '{}'), ?)", (json.dumps(observation),),
                          " AND COALESCE(json_extract(harness, '$.observed_at'), 0) <= ?", (observation["observed_at"],))

    def mark_interrupted(self, lease):
        return self._owned_write(lease, "harness = json_set(harness, '$.turn.interrupted_at', json(?))",
                                 (json.dumps(self._clock()),), " AND json_extract(harness, '$.turn') = json(?)",
                                 (json.dumps(lease.harness["turn"]),))

    def _owned_write(self, lease, assignment, values, condition="", checks=()):
        with self._transaction():
            return self._connection.execute(
                f"UPDATE leases SET {assignment} WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?{condition}",
                (*values, lease.issue, lease.role, lease.session.dispatch, lease.session.terminal, *checks)).rowcount

    def replace_session(self, issue, role, session, *, previously=None, spawned_by=None, log=None,
                        same_model_fallback=False, base=None):
        self._validate_account(session)
        kind = log if log is None or isinstance(log, str) else log[0]
        with self._transaction(immediate=True):
            current = self._session(issue, role)
            if current is None:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")
            if previously is not None:
                if current == session:
                    return False
                if current != previously:
                    raise SessionMismatch(f"Current session does not own the lease for issue {issue} ({role}).")
                if kind == "handed_off" and previously.dispatch != session.dispatch:
                    move = self._connection.execute(
                        "SELECT text FROM event_intents WHERE dispatch = ? AND kind = 'moved'",
                        (previously.dispatch,)).fetchone()
                    if move is not None:
                        log = ("moved", move["text"])
            if spawned_by is not None:
                self._record_spawned(issue, session, spawned_by)
            self._connection.execute(
                "UPDATE leases SET dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?, "
                "harness = NULL, same_model_fallback = ?, tier_started_at = CASE WHEN tier != ? THEN ? ELSE tier_started_at END "
                "WHERE issue = ? AND role = ?",
                (*astuple(session), same_model_fallback, session.tier, self._clock(), issue, role))
            if role == "coder" and base is not None and not record_session_base(self, issue, session.dispatch, base):
                raise SessionMismatch("could not record the successor coder's starting commit")
            if previously is not None and current.dispatch == session.dispatch and kind == "rerouted":
                _, reason = events.checked(log)
                route = session.route if current.route != session.route else None
                self._connection.execute("INSERT OR REPLACE INTO event_intents VALUES (?, 'rerouted', ?, ?)",
                                         (session.dispatch, reason, route))
            else:
                self._write_event(issue, role, session, log)
        return True

    def reroute_route(self, dispatch):
        intent = events.reroute_intent(self._connection, dispatch)
        return intent["route"] if intent else None

    def _session(self, issue, role):
        row = self._connection.execute("SELECT dispatch, terminal, host, account, route, tier FROM leases "
                                       "WHERE issue = ? AND role = ?", (issue, role)).fetchone()
        if row is None:
            return None
        session = LeaseSession(*row)
        return replace(session, account="") if self._account_mismatch(session.account, session.route) else session

    def request_move(self, lease, reason):
        with self._transaction():
            return self._connection.execute(
                """INSERT INTO event_intents (dispatch, kind, text)
                   SELECT dispatch, 'moved', ? FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
                   ON CONFLICT (dispatch, kind) DO UPDATE SET text = excluded.text""",
                (reason, lease.issue, lease.role, lease.session.dispatch, lease.session.terminal)).rowcount == 1

    def move_requests(self):
        return dict(self._connection.execute("SELECT dispatch, text FROM event_intents WHERE kind = 'moved'"))

    def forget_move(self, dispatch):
        with self._transaction():
            return self._connection.execute("DELETE FROM event_intents WHERE dispatch = ? AND kind = 'moved'",
                                            (dispatch,)).rowcount == 1

    def record_escalation(self, issue, number, reason):
        self._connection.execute(
            """UPDATE leases SET escalations = ?, escalation_reason = ?, escalated_at = ?
               WHERE issue = ? AND role = 'coder' AND escalations < ?""",
            (number, reason, self._clock(), issue, number))

    def promote_coder(self, issue, session, number, reason, *, log=None):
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
        self._write_event(issue, "coder", session, log)

    def backstop(self, issue, tier):
        row = self._connection.execute(
            "SELECT state FROM backstop WHERE issue = ? AND tier = ?", (issue, tier)
        ).fetchone()
        return json.loads(row["state"]) if row else {}

    def save_backstop(self, lease, state):
        with self._transaction():
            self._connection.execute(
                """INSERT INTO backstop (issue, tier, state)
                   SELECT issue, tier, ? FROM leases WHERE issue = ? AND role = 'coder' AND tier = ?
                       AND dispatch = ? AND terminal = ? AND escalations = ?
                   ON CONFLICT (issue, tier) DO UPDATE SET state = excluded.state""",
                (json.dumps(state), lease.issue, lease.session.tier, lease.session.dispatch,
                 lease.session.terminal, lease.escalations),
            )

    def restart_session(self, lease, session, *, managed=False, log=None, request=None, publication=None):
        self._validate_account(session)
        harness = MANAGED_HARNESS if managed else None
        with self._transaction(immediate=True):
            current = self._session(lease.issue, lease.role)
            if current != lease.session:
                return bool(request and current == session and self._connection.execute(
                    "SELECT 1 FROM question_launches WHERE launch = ? AND dispatch = ?",
                    (request, session.dispatch)).fetchone())
            if request is not None:
                if self.replacement_request(lease.session.dispatch) != request:
                    return False
                bound = self._connection.execute(
                    """UPDATE question_launches SET dispatch = ? WHERE launch = ? AND EXISTS
                       (SELECT 1 FROM leases WHERE issue = ? AND role = ? AND restarts = ?)""",
                    (session.dispatch, request, lease.issue, lease.role, lease.restarts))
                if not bound.rowcount:
                    return False
            reroute = events.reroute_intent(self._connection, lease.session.dispatch)
            result = self._connection.execute(
                """UPDATE leases SET dispatch = ?, terminal = ?, host = ?, account = ?, route = ?, tier = ?,
                       restarts = restarts + 1, updated_at = ?, prompted_at = NULL, harness = ?
                   WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ? AND restarts = ?""",
                (*astuple(session), self._clock(), harness, lease.issue, lease.role, lease.session.dispatch,
                 lease.session.terminal, lease.restarts),
            )
            if result.rowcount == 1:
                if publication is not None:
                    submissions.stage_publication(self, lease, session, *publication)
                self._write_event(lease.issue, lease.role, session, events.restart_log(log, reroute, lease.session, session))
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

    def delete_lease(self, issue, role, *, session=None, log=None):
        match = "issue = ? AND role = ?"
        values = (issue, role)
        if session is not None:
            match += " AND dispatch = ? AND terminal = ?"
            values += (session.dispatch, session.terminal)
        with self._transaction():
            gone = self._connection.execute(f"DELETE FROM leases WHERE {match} RETURNING *", values).fetchall()
            if gone:
                self._write_event(issue, role, LeaseSession(**known(LeaseSession, gone[0])), log)
            return bool(gone)

    def expire_test_slots(self, _cutoff):
        pass

    def list_leases(self):
        rows = self._connection.execute(
            f"""SELECT issue, role, repository, stage, "commit", dispatch, terminal, host, account, route, tier, {WAKE} AS wake,
               restarts, started_at, updated_at, prompted_at, escalations, escalation_reason, escalated_at,
               tier_started_at, harness, same_model_fallback, CASE WHEN role = 'coder' THEN (
                   SELECT json_group_array(route) FROM (
                       SELECT route, 0 AS confirmed FROM coder_routes WHERE issue = leases.issue
                       UNION ALL SELECT route, 1 FROM confirmed_coder_routes WHERE issue = leases.issue
                       ORDER BY confirmed, route
                   )) ELSE '[]' END AS coder_routes, CASE WHEN role = 'coder' THEN (SELECT exited_at FROM worker_exits
               WHERE dispatch = leases.dispatch AND terminal = leases.terminal) END AS exited_at FROM leases ORDER BY issue, role""").fetchall()
        spawned = {}
        sessions = self._connection.execute("SELECT issue, dispatch, terminal, host, done FROM spawned ORDER BY rowid")
        for issue, dispatch, terminal, host, done in sessions:
            spawned.setdefault(issue, []).append({"dispatch": dispatch, "terminal": terminal, "host": host, "done": bool(done)})
        now = self._clock()
        return [self._lease(row, now, spawned.get(row["issue"], []) if row["role"] == "coder" else []) for row in rows]

    def _change(self, issue, role, assignment, values):
        with self._transaction():
            result = self._connection.execute(
                f"UPDATE leases SET {assignment} WHERE issue = ? AND role = ?", (*values, issue, role)
            )
            if not result.rowcount:
                raise LeaseNotFound(f"No lease for issue {issue} ({role}).")

    def _lease(self, row, now, spawned):
        fields = known(Lease, row)
        fields["wake"] = json.loads(row["wake"] or "null")
        session = known(LeaseSession, row)
        fields["coder_routes"] = json.loads(fields["coder_routes"])
        harness = json.loads(fields["harness"] or "null")
        fields["harness"] = (harness or {}) | {"confirmed_exit": True} if row["exited_at"] is not None else harness
        fields["same_model_fallback"] = bool(fields["same_model_fallback"])
        if self._account_mismatch(session["account"], session["route"]):
            session["account"] = ""
        return Lease(**fields, session=LeaseSession(**session), age_seconds=max(0, now - fields["updated_at"]), spawned=spawned)
