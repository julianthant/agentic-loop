import json

RELEASES_SCHEMA = (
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


class Releases:
    def begin_release(self, issue, operation, reason, targets, claim):
        with self._connection:
            if self.release_operation(issue) is None and self.release_receipt(operation) is None:
                hold = self._connection.execute("SELECT question, pending FROM question_holds WHERE issue = ?",
                                                (issue,)).fetchone()
                holds = None if hold is None else {"question": hold["question"], "pending": hold["pending"]}
                self._connection.execute(
                    "INSERT INTO release_operations (id, issue, reason, targets, claim, holds) VALUES (?, ?, ?, ?, ?, ?)",
                    (operation, issue, reason, json.dumps(targets), claim, json.dumps(holds)))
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
            if holds is not None:
                self._cancel_hold(row["issue"], holds["question"], holds["pending"])
            self._connection.execute("UPDATE release_operations SET finished = 1 WHERE id = ?", (operation,))

    def _cancel_hold(self, issue, question, pending):
        if question is not None:
            self._connection.execute(
                "UPDATE question_holds SET question = NULL, role = NULL, dispatch = NULL, restored = 0 "
                "WHERE issue = ? AND question = ?", (issue, question))
        if pending is not None:
            self._connection.execute(
                "UPDATE question_holds SET pending = NULL, pending_role = NULL, pending_dispatch = NULL "
                "WHERE issue = ? AND pending = ?", (issue, pending))
        self._connection.execute(
            "DELETE FROM question_holds WHERE issue = ? AND question IS NULL AND pending IS NULL", (issue,))
