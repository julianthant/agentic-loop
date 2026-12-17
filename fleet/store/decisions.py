import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from time import time

from . import seats
from .accounts import AccountsStoreError
from .database import connect
from .columns import known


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
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _connect(self, *, write=True):
        try:
            with closing(connect(self.path)) as connection, connection:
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
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS mail_journal (seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, "
                    "message TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS superseded_questions (id TEXT PRIMARY KEY)")
                connection.execute("CREATE TABLE IF NOT EXISTS forward_targets (id TEXT PRIMARY KEY, terminal TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS backstop_waits (message_id TEXT PRIMARY KEY, "
                                   "settle_key TEXT NOT NULL, issue INTEGER NOT NULL, wait TEXT NOT NULL)")
                connection.execute("CREATE TABLE IF NOT EXISTS backstop_settlements (settle_key TEXT PRIMARY KEY, "
                                   "issue INTEGER NOT NULL, wait TEXT NOT NULL, settled_at REAL NOT NULL)")
                yield connection
        except sqlite3.Error as error:
            raise AccountsStoreError("Could not access the decision list") from error

    def add(self, decision, *, replaces=None):
        with self._connect() as connection:
            connection.execute("DELETE FROM decisions WHERE message_id = ? AND kind = ?", (decision.message_id, replaces))
            return connection.execute(
                "INSERT OR IGNORE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                tuple(asdict(decision).values()),
            ).rowcount == 1

    def publish_custody(self, decision, held):
        with self._connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS custody_delivered (
                message_id TEXT PRIMARY KEY, held INTEGER NOT NULL)""")
            if connection.execute("INSERT OR IGNORE INTO custody_delivered VALUES (?, ?)",
                                  (decision.message_id, held)).rowcount:
                connection.execute("INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                   tuple(asdict(decision).values()))
            elif not held:
                connection.execute(
                    """DELETE FROM decisions WHERE message_id IN
                    (SELECT message_id FROM custody_delivered WHERE message_id = ? AND held = 1)""",
                    (decision.message_id,))
            return connection.execute("SELECT 1 FROM decisions WHERE message_id = ?",
                                      (decision.message_id,)).fetchone() is not None

    def sync_backstop(self, repository, decisions, *, items=None, waits=None, now=0, hold=0, retain=frozenset()):
        rows = {row.message_id: row for row in decisions if ":custody:" not in row.message_id}
        items, waits = items or {}, waits or {}
        recorded = [(key, *items[key], waits[items[key][1]]) for key in rows
                    if key in items and waits.get(items[key][1]) is not None]
        prefix = f"{repository}#"
        with self._connect() as connection:
            existing = {row["message_id"] for row in connection.execute(
                "SELECT message_id FROM decisions WHERE kind = 'stuck' AND sender = ?", (repository,)
            )}
            connection.executemany("DELETE FROM backstop_waits WHERE message_id = ?", (
                (row["message_id"],) for row in connection.execute("SELECT message_id FROM backstop_waits").fetchall()
                if row["message_id"].startswith(prefix)))
            connection.executemany("INSERT INTO backstop_waits VALUES (?, ?, ?, ?)", recorded)
            held = set()
            for row in connection.execute("SELECT * FROM backstop_settlements").fetchall():
                if not row["settle_key"].startswith(prefix):
                    continue
                if now - row["settled_at"] >= hold or row["issue"] in waits and waits[row["issue"]] != row["wait"]:
                    connection.execute("DELETE FROM backstop_settlements WHERE settle_key = ?", (row["settle_key"],))
                else:
                    held.add(row["settle_key"])
            held = {key for key in rows if key in items and items[key][0] in held}
            pending = {key: tuple(asdict(row).values()) for key, row in rows.items() if key not in held}
            connection.executemany("DELETE FROM decisions WHERE message_id = ?", (
                (key,) for key in existing - pending.keys() if key not in retain and key.rpartition(":")[0] not in retain))
            connection.executemany("INSERT OR IGNORE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)", pending.values())

    def sync_pull(self, repository, decision=None):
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
            connection.execute("DELETE FROM forward_targets WHERE id = ?", (message_id,))

    def hold_notice(self, message_id):
        with self._connect() as connection:
            return connection.execute(
                "UPDATE decisions SET kind = 'idle stop', answer = 'held' "
                "WHERE message_id = ? AND forward_id IS NULL AND answer IS NULL",
                (message_id,)).rowcount == 1

    def commit_stop_send(self, message_id, forward_id, marker, sender, received_at):
        with self._connect() as connection:
            wrote = connection.execute(
                "UPDATE decisions SET forward_id = ? WHERE message_id = ? AND forward_id IS NULL",
                (forward_id, message_id)).rowcount == 1
            connection.execute("DELETE FROM forward_targets WHERE id = ?", (message_id,))
            if not wrote:
                return
            if connection.execute("SELECT 1 FROM decisions WHERE message_id = ?", (marker,)).fetchone():
                connection.execute(
                    "UPDATE decisions SET received_at = ? WHERE message_id = ?", (received_at, marker))
                return
            connection.execute(
                "INSERT INTO decisions VALUES (?, 'stop rate', ?, '', '', ?, ?, 'held')",
                (marker, sender, received_at, marker))

    def forward_target(self, message_id, terminal):
        with self._connect() as connection:
            if terminal:
                connection.execute(
                    "INSERT OR IGNORE INTO forward_targets SELECT message_id, ? FROM decisions "
                    "WHERE message_id = ? AND forward_id IS NULL AND answer IS NULL", (terminal, message_id))
            target = connection.execute("SELECT terminal FROM forward_targets WHERE id = ?", (message_id,)).fetchone()
            return target["terminal"] if target else None

    def release_forward(self, message_id, terminal):
        with self._connect() as connection:
            connection.execute("DELETE FROM forward_targets WHERE id = ? AND terminal = ?", (message_id, terminal))

    def record_answer(self, forward_id, answer):
        with self._connect() as connection:
            return connection.execute(
                "UPDATE decisions SET answer = ? WHERE forward_id = ? AND answer IS NULL AND kind != 'pull'",
                (answer, forward_id),
            ).rowcount == 1

    def resolve(self, message_id):
        with self._connect() as connection:
            connection.execute("DELETE FROM decisions WHERE message_id = ?", (message_id,))

    def supersede(self, questions):
        if not questions:
            return set()
        settled = set()
        with self._connect() as connection:
            for question in questions:
                if not connection.execute(
                        "INSERT OR IGNORE INTO superseded_questions SELECT ? WHERE NOT EXISTS "
                        "(SELECT 1 FROM decisions WHERE message_id = ? AND (answer IS NOT NULL OR forward_id IN "
                        "(SELECT json_extract(message, '$.thread_id') FROM mail_journal)))",
                        (question, question)).rowcount:
                    continue
                connection.execute("DELETE FROM decisions WHERE message_id = ?", (question,))
                connection.execute("DELETE FROM mail_journal WHERE id = ?", (question,))
                connection.execute("DELETE FROM forward_targets WHERE id = ?", (question,))
                settled.add(question)
        return settled

    def settle_stranded(self, forwards, now=None, *, manual=False):
        settled_at = time() if now is None else now
        outcomes = {}
        with self._connect() as connection:
            for question, forward_id in forwards.items():
                held = connection.execute(
                    "SELECT kind, forward_id, answer IS NOT NULL AND answer != 'held' AS stored "
                    "FROM decisions WHERE message_id = ?", (question,)).fetchone()
                if manual:
                    if held is None:
                        continue
                    if held["kind"] in ("question", "stop"):
                        raise ValueError(
                            f"cannot settle worker request {question}; answer it through the mail session "
                            "or let Fleet finish delivering the existing reply")
                    forward_id = held["forward_id"]
                connection.execute(
                    "INSERT OR REPLACE INTO backstop_settlements SELECT settle_key, issue, wait, ? FROM decisions "
                    "JOIN backstop_waits USING (message_id) WHERE message_id = ? AND kind = 'stuck'", (settled_at, question))
                connection.execute("INSERT OR IGNORE INTO superseded_questions VALUES (?)", (question,))
                connection.execute("DELETE FROM decisions WHERE message_id = ?", (question,))
                connection.execute("DELETE FROM forward_targets WHERE id = ?", (question,))
                rows = connection.execute(
                    "SELECT id FROM mail_journal WHERE json_extract(message, '$.thread_id') = ?", (forward_id,)
                ).fetchall() if forward_id else []
                stored = bool(held and held["stored"])
                for undeliverable in [row["id"] for row in rows] + ([forward_id] if stored else []):
                    connection.execute("INSERT OR IGNORE INTO superseded_questions VALUES (?)", (undeliverable,))
                    connection.execute("DELETE FROM mail_journal WHERE id = ?", (undeliverable,))
                outcomes[question] = ([row["id"] for row in rows], stored, forward_id)
        return outcomes

    def list_decisions(self):
        with self._connect(write=False) as connection:
            rows = connection.execute("SELECT * FROM decisions ORDER BY received_at, message_id").fetchall()
        return [Decision(**known(Decision, row)) for row in rows]

    def read_request(self, new):
        with self._connect() as connection:
            connection.execute("INSERT OR IGNORE INTO mail_read VALUES (1, ?)", (new,))
            return connection.execute("SELECT request FROM mail_read").fetchone()["request"]

    def journal(self, request, messages):
        with self._connect() as connection:
            if not connection.execute("DELETE FROM mail_read WHERE request = ?", (request,)).rowcount:
                return
            connection.executemany(
                "INSERT OR IGNORE INTO mail_journal (id, message) SELECT ?, ? "
                "WHERE NOT EXISTS (SELECT 1 FROM superseded_questions WHERE id = ?)",
                ((message["id"], json.dumps(message), message["id"]) for message in messages))

    def journaled(self):
        with self._connect(write=False) as connection:
            rows = connection.execute("SELECT message FROM mail_journal ORDER BY seq").fetchall()
        return [json.loads(row["message"]) for row in rows]

    def has_mail(self):
        with self._connect(write=False) as connection:
            return bool(connection.execute("SELECT 1 FROM mail_journal UNION ALL SELECT 1 FROM decisions LIMIT 1")
                        .fetchone())

    def lease_free_aliases(self):
        with self._connect(write=False) as connection:
            return seats.lease_free_aliases(connection)

    def receive(self, message_id, decision=None, *, thread=None, answer=None):
        with self._connect() as connection:
            if not connection.execute("DELETE FROM mail_journal WHERE id = ?", (message_id,)).rowcount:
                return False
            if decision is not None:
                connection.execute("INSERT OR IGNORE INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                   tuple(asdict(decision).values()))
            if thread is not None:
                connection.execute(
                    "UPDATE decisions SET answer = ? WHERE forward_id = ? AND answer IS NULL AND kind != 'pull'",
                    (answer, thread))
            return True

    def custody(self):
        with self._connect(write=False) as connection:
            rows = connection.execute(
                "SELECT 'question' AS kind, message_id AS id, sender AS value FROM decisions WHERE kind = 'question' "
                "UNION ALL SELECT 'mail', id, message FROM mail_journal "
                "UNION ALL SELECT 'read', NULL, request FROM mail_read").fetchall()
        return (next((row["value"] for row in rows if row["kind"] == "read"), None),
                [(row["id"], row["value"]) for row in rows if row["kind"] == "question"],
                [json.loads(row["value"]) for row in rows if row["kind"] == "mail"])
