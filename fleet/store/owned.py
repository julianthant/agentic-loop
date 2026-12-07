"""Ticket resources outlive leases until cleanup acknowledges their removal."""

from dataclasses import dataclass


OWNED_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS owned (
        issue INTEGER NOT NULL,
        kind TEXT NOT NULL,
        host TEXT NOT NULL,
        identity TEXT NOT NULL,
        detail TEXT,
        PRIMARY KEY (issue, kind, host, identity)
    )""",
    """CREATE TRIGGER IF NOT EXISTS owned_lease_terminal AFTER INSERT ON leases
    BEGIN INSERT OR IGNORE INTO owned VALUES (NEW.issue, 'terminal', NEW.host, NEW.terminal, NEW.dispatch); END""",
    """CREATE TRIGGER IF NOT EXISTS owned_replacement_terminal AFTER UPDATE OF terminal, host, dispatch ON leases
    BEGIN INSERT OR IGNORE INTO owned VALUES (NEW.issue, 'terminal', NEW.host, NEW.terminal, NEW.dispatch); END""",
)


@dataclass(frozen=True)
class Owned:
    issue: int
    kind: str
    host: str
    identity: str
    detail: str | None


class OwnedResources:
    def record_owned(self, issue, kind, host, identity, detail=None):
        with self._transaction(immediate=True):
            self._connection.execute("INSERT OR IGNORE INTO owned VALUES (?, ?, ?, ?, ?)",
                                     (issue, kind, host, identity, detail))

    def own_worktree(self, issue, host, path, branch):
        self.record_owned(issue, "worktree", host, path, branch)

    def owned(self, issue=None):
        query = "SELECT * FROM owned"
        if issue is not None:
            query += " WHERE issue = ?"
        return [Owned(**row) for row in self._connection.execute(query + " ORDER BY rowid",
                                                                () if issue is None else (issue,))]

    def owned_issues(self):
        return {row["issue"] for row in self._connection.execute("SELECT DISTINCT issue FROM owned")}

    def forget_owned(self, resource):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM owned WHERE issue = ? AND kind = ? AND host = ? AND identity = ?",
                                     (resource.issue, resource.kind, resource.host, resource.identity))

    def forget_worktree(self, issue, host, path):
        with self._transaction(immediate=True):
            self._connection.execute(
                "DELETE FROM owned WHERE issue = ? AND kind = 'worktree' AND host = ? AND identity = ?",
                (issue, host, path),
            )
