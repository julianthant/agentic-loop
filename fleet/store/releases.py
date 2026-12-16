import json
import re
from contextlib import contextmanager
from dataclasses import asdict

from .authors import review_author
from .errors import StoreError

RELEASES_SCHEMA = (
    "DROP TABLE IF EXISTS question_holds",
    """CREATE TABLE IF NOT EXISTS hold_owners (
        issue INTEGER PRIMARY KEY,
        op INTEGER NOT NULL,
        kind TEXT NOT NULL,
        question TEXT,
        role TEXT,
        dispatch TEXT,
        stage_dispatch TEXT,
        stage_terminal TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS hold_operations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        issue INTEGER NOT NULL,
        kind TEXT NOT NULL,
        question TEXT,
        role TEXT,
        dispatch TEXT
    )""",
    """CREATE TRIGGER IF NOT EXISTS cancel_hold_operations AFTER DELETE ON leases
    BEGIN
        DELETE FROM hold_operations WHERE issue = OLD.issue AND role = OLD.role AND dispatch = OLD.dispatch;
        DELETE FROM hold_owners WHERE issue = OLD.issue AND role = OLD.role AND kind = 'question';
    END""",
    """CREATE TABLE IF NOT EXISTS release_operations (
        id TEXT PRIMARY KEY,
        issue INTEGER NOT NULL,
        reason TEXT NOT NULL,
        targets TEXT NOT NULL,
        claim TEXT,
        holds TEXT NOT NULL,
        done TEXT NOT NULL DEFAULT '[]',
        finished INTEGER NOT NULL DEFAULT 0,
        rule TEXT NOT NULL DEFAULT 'adopt'
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_unfinished_release ON release_operations (issue) WHERE NOT finished""",
)
PROVISIONAL = "ask:%"
ADOPTED_VERDICT = "adopt"


def migrate_releases(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(release_operations)")}
    if columns and "rule" not in columns:
        connection.execute("ALTER TABLE release_operations ADD COLUMN rule TEXT NOT NULL DEFAULT 'adopt'")


class Holds:
    def hold(self, issue):
        row = self._connection.execute("SELECT * FROM hold_owners WHERE issue = ?", (issue,)).fetchone()
        return None if row is None else dict(row)

    def hold_operations(self, issue):
        return [dict(row) for row in self._connection.execute(
            "SELECT * FROM hold_operations WHERE issue = ? ORDER BY id", (issue,))]

    def begin_link(self, issue, question):
        with self.question_admission():
            existing = self._connection.execute(
                "SELECT id, role FROM hold_operations WHERE issue = ? AND kind = 'question' AND question = ?",
                (issue, question)).fetchone()
            if existing is not None:
                return existing["id"]
            row = self._connection.execute(
                """SELECT questions.role, questions.dispatch FROM questions JOIN leases
                   ON leases.issue = questions.issue AND leases.role = questions.role
                   WHERE questions.id = ? AND questions.issue = ? AND questions.id NOT LIKE ?""",
                (question, issue, PROVISIONAL)).fetchone()
            if row is None or self._fenced(issue, row["role"]):
                return None
            return self._connection.execute(
                "INSERT INTO hold_operations (issue, kind, question, role, dispatch) VALUES (?, 'question', ?, ?, "
                "(SELECT dispatch FROM leases WHERE issue = ? AND role = ?))",
                (issue, question, row["role"], issue, row["role"])).lastrowid

    def begin_operator_hold(self, issue):
        with self._connection:
            return self._connection.execute(
                "INSERT INTO hold_operations (issue, kind) VALUES (?, 'operator')", (issue,)).lastrowid

    def settle_hold(self, issue, op, landed):
        with self._connection:
            row = self._connection.execute("SELECT * FROM hold_operations WHERE id = ? AND issue = ?",
                                           (op, issue)).fetchone()
            if row is None:
                return False
            if landed is None:
                return True
            self._connection.execute("DELETE FROM hold_operations WHERE id = ?", (op,))
            if not landed:
                return True
            self._connection.execute("DELETE FROM hold_operations WHERE issue = ? AND id < ?", (issue, op))
            self._connection.execute(
                "INSERT OR REPLACE INTO hold_owners (issue, op, kind, question, role, dispatch) VALUES (?, ?, ?, ?, ?, ?)",
                (issue, op, row["kind"], row["question"], row["role"], row["dispatch"]))
            return True

    def hold_state(self, issue, role, *, dispatch, terminal):
        owner = self.hold(issue)
        if self.hold_operations(issue):
            return "unsettled"
        if owner is None:
            return None
        if owner["kind"] == "operator":
            return "operator"
        owned = owner["role"] == role and self._connection.execute(
            """SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
               AND NOT EXISTS (SELECT 1 FROM questions WHERE id = ?)""",
            (issue, role, dispatch, terminal, owner["question"])).fetchone() is not None
        return "resolved" if owned else "held"

    def restore_hold(self, issue, op, *, dispatch, terminal):
        with self._connection:
            self._connection.execute(
                "UPDATE hold_owners SET stage_dispatch = ?, stage_terminal = ? WHERE issue = ? AND op = ?",
                (dispatch, terminal, issue, op))

    def retire_hold(self, issue, op, *, role, dispatch, terminal):
        with self._connection:
            return self._connection.execute(
                """DELETE FROM hold_owners WHERE issue = ? AND op = ? AND stage_dispatch = ? AND stage_terminal = ?
                   AND EXISTS (SELECT 1 FROM leases WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?)""",
                (issue, op, dispatch, terminal, issue, role, dispatch, terminal)).rowcount == 1

    def question_holds(self):
        linked = {row["issue"]: row["role"] for row in self._connection.execute(
            "SELECT issue, role FROM hold_owners WHERE kind = 'question'")}
        owned = {row["issue"] for row in self._connection.execute("SELECT issue FROM hold_owners")}
        for row in self._connection.execute(
                "SELECT issue, role FROM hold_operations WHERE kind = 'question' ORDER BY id"):
            if row["issue"] not in owned:
                linked.setdefault(row["issue"], row["role"])
        return linked


class Releases(Holds):
    def begin_release(self, issue, operation, reason, targets, claim, *, uncertain=()):
        with self._transaction(immediate=True):
            if self.release_operation(issue) is None and self.release_receipt(operation) is None:
                owner = self.hold(issue)
                holds = {"owner": None if owner is None else owner["op"], "uncertain": uncertain,
                         "operations": [row["id"] for row in self.hold_operations(issue)]}
                state = self._connection.execute("SELECT worktree FROM tickets WHERE issue = ?", (issue,)).fetchone()
                if state:
                    holds |= {"had_round": True, "worktree": state["worktree"]}
                self._connection.execute(
                    "INSERT INTO release_operations (id, issue, reason, targets, claim, holds, rule) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (operation, issue, reason, json.dumps(targets), claim, json.dumps(holds), ADOPTED_VERDICT))
                self._connection.execute("DELETE FROM tickets WHERE issue = ?", (issue,))
        return self.release_operation(issue)

    def released_worktree(self, issue, host):
        operation = self.release_operation(issue)
        if operation and (saved := operation["holds"].get("worktree")):
            return saved
        owned = {row.identity for row in self.owned(issue) if row.kind == "worktree" and row.host == host}
        return owned.pop() if len(owned) == 1 else None

    def release_reviewer(self, lease, worktree, log):
        issue, session = lease.issue, lease.session
        with self._transaction(immediate=True):
            if self._session(issue, "reviewer") != session:
                return False
            operation = self.release_operation(issue)
            attempt = self.review_attempt(issue)
            if (operation and not operation["holds"].get("had_round")
                    and operation["targets"] == [{"role": "reviewer", "session": asdict(session)}]
                    and attempt and attempt.owner == "loop" and attempt.phase == "bound"
                    and attempt.dispatch == session.dispatch and lease.stage == "Reviewing"):
                self._restore_review(lease, attempt, worktree)
                self.release_step_done(operation["id"], "review_restored")
            return self.delete_lease(issue, "reviewer", session=session, log=log)

    def _restore_review(self, lease, attempt, worktree):
        issue, repo, host = lease.issue, lease.repository, lease.session.host
        prefix = f"fleet:{repo}#{issue}:loop-review:{attempt.sha}:"
        count = re.fullmatch(re.escape(prefix) + r"([0-9]+)(?::after:.+)?", attempt.request)
        author = review_author(self, issue, attempt.sha)
        coder = self._connection.execute(
            """SELECT dispatch, kind, text FROM events WHERE issue = ? AND role = 'coder'
               AND kind != 'worker_exited' ORDER BY id DESC LIMIT 1""", (issue,)).fetchone()
        owned = self.owned(issue)
        branches = [r.detail for r in owned if r.kind == "worktree" and r.host == host and r.identity == worktree]
        terminals = [r.identity for r in owned if r.kind == "terminal" and r.host == host
                     and coder and r.detail == coder["dispatch"]]
        if (lease.commit != attempt.sha or not count
                or not author or not coder or coder["kind"] != "ended" or coder["text"] != "handed off to loop"
                or len(branches) != 1 or not branches[0] or len(terminals) != 1
                or self.ticket_round(repo, issue) or self._session(issue, "coder")):
            raise StoreError("Cannot restore the bound review from the recorded handoff")
        self._connection.execute(
            """INSERT INTO tickets (repository, issue, state, head_sha, branch, worktree, ci_rounds, tier,
               updated_at, host, dispatch, terminal, fix_rounds, coder_route)
               VALUES (?, ?, 'ci_green', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
            (repo, issue, attempt.sha, branches[0], worktree, lease.session.tier, self._clock(), host,
             coder["dispatch"], terminals[0], int(count[1]), author))

    def acknowledge_close(self, lease, log):
        with self._transaction(immediate=True):
            if self._session(lease.issue, lease.role) != lease.session:
                return False
            if lease.role == "coder" and (parked := self.parked_coder(lease.issue)) and parked.session == lease.session:
                self.forget_parked_coder(parked)
            return self.delete_lease(lease.issue, lease.role, session=lease.session, log=log)

    def release_operation(self, issue):
        return self._operation("issue = ? AND NOT finished", issue)

    def release_receipt(self, operation):
        return self._operation("id = ?", operation)

    def _operation(self, where, value):
        row = self._connection.execute(f"SELECT * FROM release_operations WHERE {where}", (value,)).fetchone()
        if row is None:
            return None
        return {"id": row["id"], "issue": row["issue"], "reason": row["reason"], "targets": json.loads(row["targets"]),
                "claim": row["claim"], "holds": json.loads(row["holds"]), "done": json.loads(row["done"]),
                "finished": bool(row["finished"]), "rule": row["rule"]}

    def release_step_done(self, operation, step):
        with self._transaction(immediate=True):
            row = self._connection.execute("SELECT done FROM release_operations WHERE id = ? AND NOT finished",
                                           (operation,)).fetchone()
            if row is None:
                return
            done = json.loads(row["done"])
            if step not in done:
                self._connection.execute("UPDATE release_operations SET done = ? WHERE id = ?",
                                         (json.dumps([*done, step]), operation))

    def finish_release(self, operation):
        with self._connection:
            row = self._connection.execute("SELECT issue, holds FROM release_operations WHERE id = ? AND NOT finished",
                                           (operation,)).fetchone()
            if row is None:
                return
            holds = json.loads(row["holds"])
            ops = [op for op in (holds["owner"], *holds["operations"]) if op is not None]
            marks = ", ".join("?" * len(ops))
            if ops:
                self._connection.execute(f"DELETE FROM hold_owners WHERE issue = ? AND op IN ({marks})",
                                         (row["issue"], *ops))
                self._connection.execute(f"DELETE FROM hold_operations WHERE issue = ? AND id IN ({marks})",
                                         (row["issue"], *ops))
            self._connection.execute("UPDATE release_operations SET finished = 1 WHERE id = ?", (operation,))

    def released_rule(self, issue):
        row = self._connection.execute(
            "SELECT rule FROM release_operations WHERE issue = ? AND finished ORDER BY rowid DESC LIMIT 1",
            (issue,)).fetchone()
        return None if row is None else row["rule"]

    def verdict_blocks_review(self, current, legacy):
        verdict = self.canonical_verdict(*current.key, current.head_sha)
        if self.released_rule(current.issue) == ADOPTED_VERDICT and verdict and verdict.routed:
            return True
        return bool(legacy or verdict)

    def adopt_released_verdict(self, repo, issue, sha, stored):
        if self.released_rule(issue) != ADOPTED_VERDICT:
            return False
        fix = stored.verdict == "FIX"
        return self._connection.execute(
            "UPDATE tickets SET state = ?, notes = ?, updated_at = ? "
            "WHERE repository = ? AND issue = ? AND head_sha = ? AND state IN ('ci_green', 'reviewing')",
            ("fix" if fix else "push", stored.findings if fix else None, self._clock(), repo, issue, sha),
        ).rowcount == 1


@contextmanager
def release_fence(database, lease, reason):
    from . import open_project

    with open_project(database) as store:
        admitted = store.fence_release(lease, reason)
    try:
        yield admitted
    finally:
        if admitted:
            with open_project(database) as store:
                store.unfence_release(lease)
