from dataclasses import dataclass

from .columns import known
from .ticket_groups import require_leader


OWNED_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS owned (
        issue INTEGER NOT NULL,
        kind TEXT NOT NULL,
        host TEXT NOT NULL,
        identity TEXT NOT NULL,
        detail TEXT,
        head TEXT,
        PRIMARY KEY (issue, kind, host, identity)
    )""",
    """CREATE TABLE IF NOT EXISTS cleanup_retries (
        issue INTEGER PRIMARY KEY, tier TEXT NOT NULL, started REAL NOT NULL,
        attempted REAL NOT NULL, attempts INTEGER NOT NULL
    )""",
    """CREATE TRIGGER IF NOT EXISTS cleanup_finished AFTER DELETE ON owned
    WHEN NOT EXISTS (SELECT 1 FROM owned WHERE issue = OLD.issue)
    BEGIN DELETE FROM cleanup_retries WHERE issue = OLD.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS cleanup_released AFTER INSERT ON leases
    BEGIN DELETE FROM cleanup_retries WHERE issue = NEW.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS owned_lease_terminal AFTER INSERT ON leases
    BEGIN INSERT OR IGNORE INTO owned VALUES (NEW.issue, 'terminal', NEW.host, NEW.terminal, NEW.dispatch, NULL); END""",
    """CREATE TRIGGER IF NOT EXISTS owned_replacement_terminal AFTER UPDATE OF terminal, host, dispatch ON leases
    BEGIN INSERT OR IGNORE INTO owned VALUES (NEW.issue, 'terminal', NEW.host, NEW.terminal, NEW.dispatch, NULL); END""",
)


def backfill_owned(connection):
    for table in ("leases", "spawned"):
        connection.execute(f"INSERT OR IGNORE INTO owned SELECT issue, 'terminal', host, terminal, dispatch, NULL FROM {table}")
    connection.execute("INSERT OR IGNORE INTO owned SELECT issue, 'terminal', host, terminal, dispatch, NULL FROM tickets")
    connection.execute("INSERT OR IGNORE INTO owned SELECT issue, 'worktree', host, worktree, branch, NULL FROM tickets")
    connection.execute("INSERT OR IGNORE INTO owned SELECT issue, 'local_branch', host, branch, NULL, NULL FROM tickets")
    connection.execute("INSERT OR IGNORE INTO owned SELECT issue, 'remote_branch', '', branch, NULL, NULL FROM tickets "
                       "WHERE head_sha IS NOT NULL")


@dataclass(frozen=True)
class Owned:
    issue: int
    kind: str
    host: str
    identity: str
    detail: str | None
    head: str | None


class OwnedResources:
    def cleanup_retries(self):
        return {row["issue"]: dict(row) for row in self._connection.execute("SELECT * FROM cleanup_retries")}

    def attempt_cleanup(self, issue, tier, now):
        with self._transaction(immediate=True):
            self._connection.execute(
                """INSERT INTO cleanup_retries SELECT ?, ?, ?, ?, 1
                   WHERE EXISTS (SELECT 1 FROM owned WHERE issue = ?)
                   AND NOT EXISTS (SELECT 1 FROM leases WHERE issue = ?)
                   ON CONFLICT(issue) DO UPDATE SET attempted = excluded.attempted, attempts = attempts + 1""",
                (issue, tier, now, now, issue, issue))

    def clear_cleanup(self, issue):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM cleanup_retries WHERE issue = ?", (issue,))

    def record_owned(self, issue, kind, host, identity, detail=None, head=None):
        with self._transaction(immediate=True):
            require_leader(self, issue)
            self._connection.execute("INSERT OR IGNORE INTO owned VALUES (?, ?, ?, ?, ?, ?)",
                                     (issue, kind, host, identity, detail, head))

    def own_worktree(self, issue, host, path, branch, head=None):
        with self._transaction(immediate=True):
            self.record_owned(issue, "worktree", host, path, branch, head)
            self.record_owned(issue, "local_branch", host, branch, head=head)

    def owned(self, issue=None):
        query = "SELECT * FROM owned"
        if issue is not None:
            query += " WHERE issue = ?"
        return [Owned(**known(Owned, row)) for row in self._connection.execute(query + " ORDER BY rowid",
                                                                () if issue is None else (issue,))]

    def owned_issues(self):
        return {row["issue"] for row in self._connection.execute("SELECT DISTINCT issue FROM owned")}

    def retain_merged_pull(self, issue, number):
        with self._transaction(immediate=True):
            self.record_owned(issue, "pr", "", str(number))
            self._connection.execute("DELETE FROM owned WHERE issue = ? AND kind = 'pr' AND identity != ?",
                                     (issue, str(number)))

    def forget_owned(self, resource):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM owned WHERE issue = ? AND kind = ? AND host = ? AND identity = ?",
                                     (resource.issue, resource.kind, resource.host, resource.identity))

    def retire_owned(self, resource):
        with self._transaction(immediate=True):
            return self._connection.execute(
                """DELETE FROM owned WHERE issue = ? AND kind = ? AND host = ? AND identity = ?
                   AND detail IS ? AND head IS ?""",
                (resource.issue, resource.kind, resource.host, resource.identity, resource.detail, resource.head),
            ).rowcount == 1

    def forget_worktree(self, issue, host, path):
        with self._transaction(immediate=True):
            self._connection.execute(
                "DELETE FROM owned WHERE issue = ? AND kind = 'worktree' AND host = ? AND identity = ?",
                (issue, host, path),
            )
