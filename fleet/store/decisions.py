"""The orchestrator's pending decisions."""

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass

from .accounts import AccountsStoreError


@dataclass(frozen=True)
class Decision:
    message_id: str
    kind: str
    sender: str
    subject: str
    body: str
    received_at: float
    forward_id: str | None = None
    answer: str | None = None


class DecisionsStore:
    """Lives in the accounts database: the Run's mail is machine-level, like the loop's check state."""

    def __init__(self, path):
        self.path = path

    @contextmanager
    def _connect(self, *, write=True):
        try:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.row_factory = sqlite3.Row
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS decisions (
                        message_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        sender TEXT NOT NULL,
                        subject TEXT NOT NULL,
                        body TEXT NOT NULL,
                        received_at REAL NOT NULL,
                        forward_id TEXT UNIQUE,
                        answer TEXT
                    )
                """)
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS mail_read (id INTEGER PRIMARY KEY CHECK (id = 1), request TEXT NOT NULL)")
                yield connection
        except sqlite3.Error as error:
            raise AccountsStoreError("Could not access the decision list") from error

    def add(self, decision):
        """List a decision once; return whether it is new."""
        with self._connect() as connection:
            return connection.execute(
                "INSERT OR IGNORE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(asdict(decision).values()),
            ).rowcount == 1

    def sync_backstop(self, repository, decisions):
        """Keep the current backstop items for one project alongside worker mail."""
        pending = {row.message_id: tuple(asdict(row).values()) for row in decisions}
        with self._connect() as connection:
            existing = {row["message_id"] for row in connection.execute(
                "SELECT message_id FROM decisions WHERE kind = 'stuck' AND sender = ?", (repository,)
            )}
            connection.executemany("DELETE FROM decisions WHERE message_id = ?", ((key,) for key in existing - pending.keys()))
            connection.executemany(
                """INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (message_id) DO UPDATE SET
                       subject = excluded.subject, received_at = excluded.received_at
                   WHERE decisions.kind = 'stuck' AND decisions.sender = excluded.sender
                       AND (decisions.received_at != excluded.received_at OR decisions.subject != excluded.subject)""",
                pending.values(),
            )

    def sync_pull(self, repository, decision=None):
        """Keep one open pull decision per project until the pull works."""
        with self._connect() as connection:
            where = "WHERE kind = 'pull' AND sender = ?"
            if decision is None:
                connection.execute(f"DELETE FROM decisions {where}", (repository,))
            elif not connection.execute(f"SELECT 1 FROM decisions {where}", (repository,)).fetchone():
                connection.execute("INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                   tuple(asdict(decision).values()))

    def mark_forwarded(self, message_id, forward_id):
        with self._connect() as connection:
            connection.execute("UPDATE decisions SET forward_id = ? WHERE message_id = ?", (forward_id, message_id))

    def record_answer(self, forward_id, answer):
        """Keep the first answer to a forward; return whether one was recorded."""
        with self._connect() as connection:
            return connection.execute(
                "UPDATE decisions SET answer = ? WHERE forward_id = ? AND answer IS NULL AND kind != 'pull'",
                (answer, forward_id),
            ).rowcount == 1

    def resolve(self, message_id):
        with self._connect() as connection:
            connection.execute("DELETE FROM decisions WHERE message_id = ?", (message_id,))

    def list_decisions(self):
        with self._connect(write=False) as connection:
            rows = connection.execute("SELECT * FROM decisions ORDER BY received_at, message_id").fetchall()
        return [Decision(**row) for row in rows]

    # The Run's mail read key: a read is replayed under it until its batch is stored.
    def read_request(self, new):
        """Return the read key still open, or open new and return it."""
        with self._connect() as connection:
            connection.execute("INSERT OR IGNORE INTO mail_read VALUES (1, ?)", (new,))
            return connection.execute("SELECT request FROM mail_read").fetchone()["request"]

    def close_read(self, request):
        with self._connect() as connection:
            connection.execute("DELETE FROM mail_read WHERE request = ?", (request,))
