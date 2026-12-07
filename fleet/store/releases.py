import json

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
        finished INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_unfinished_release ON release_operations (issue) WHERE NOT finished""",
)
PROVISIONAL = "ask:%"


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
    def begin_release(self, issue, operation, reason, targets, claim):
        with self._transaction(immediate=True):
            if self.release_operation(issue) is None and self.release_receipt(operation) is None:
                owner = self.hold(issue)
                holds = {"owner": None if owner is None else owner["op"],
                         "operations": [row["id"] for row in self.hold_operations(issue)]}
                self._connection.execute(
                    "INSERT INTO release_operations (id, issue, reason, targets, claim, holds) VALUES (?, ?, ?, ?, ?, ?)",
                    (operation, issue, reason, json.dumps(targets), claim, json.dumps(holds)))
                self._connection.execute("DELETE FROM tickets WHERE issue = ?", (issue,))
        return self.release_operation(issue)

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
                "finished": bool(row["finished"])}

    def release_step_done(self, operation, step):
        with self._connection:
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
