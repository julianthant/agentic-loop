import json

RELEASES_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS releases (
        issue INTEGER PRIMARY KEY,
        id TEXT NOT NULL,
        reason TEXT NOT NULL,
        targets TEXT NOT NULL,
        done TEXT NOT NULL DEFAULT '[]',
        began_at REAL NOT NULL
    )""",
)


class Releases:
    def begin_release(self, issue, operation, reason, targets):
        with self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO releases (issue, id, reason, targets, began_at) VALUES (?, ?, ?, ?, ?)",
                (issue, operation, reason, json.dumps(targets), self._clock()))
        return self.release_operation(issue)

    def release_operation(self, issue):
        row = self._connection.execute("SELECT id, reason, targets, done FROM releases WHERE issue = ?",
                                       (issue,)).fetchone()
        if row is None:
            return None
        return {"id": row["id"], "reason": row["reason"], "targets": json.loads(row["targets"]),
                "done": json.loads(row["done"])}

    def release_step_done(self, issue, operation, step):
        with self._connection:
            row = self._connection.execute("SELECT done FROM releases WHERE issue = ? AND id = ?",
                                           (issue, operation)).fetchone()
            if row is None:
                return
            done = json.loads(row["done"])
            if step not in done:
                self._connection.execute("UPDATE releases SET done = ? WHERE issue = ? AND id = ?",
                                         (json.dumps([*done, step]), issue, operation))

    def finish_release(self, issue, operation):
        with self._connection:
            self._connection.execute(
                """DELETE FROM question_holds WHERE issue = ? AND linked_at <= (
                       SELECT began_at FROM releases WHERE issue = ? AND id = ?)""", (issue, issue, operation))
            self._connection.execute("DELETE FROM releases WHERE issue = ? AND id = ?", (issue, operation))
