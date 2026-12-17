from . import ticket_capacity
from .authors import NOW
from .lease_rows import SessionMismatch
from .parked import WAKING_STAGE
from .landing_batch import BATCH_SCHEMA, RESOLUTION_SCHEMA, LandingBatches
from .landing_mode import GATE_ROUND, MODE_SCHEMA, LandingModes

GATE_DONE = "Gate round handed back."
SLOT_SCHEMA = (
    BATCH_SCHEMA,
    MODE_SCHEMA,
    *RESOLUTION_SCHEMA,
    """CREATE TABLE IF NOT EXISTS batch_pulls (
        repository TEXT NOT NULL, pull INTEGER NOT NULL, pin TEXT NOT NULL, ready_at REAL,
        generation INTEGER, PRIMARY KEY(repository, pull))""",
    "CREATE TABLE IF NOT EXISTS operator_auth (digest TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS landing_slot (
        repository TEXT NOT NULL, issue INTEGER NOT NULL, ready_at REAL NOT NULL, held INTEGER NOT NULL DEFAULT 0,
        held_at REAL, PRIMARY KEY (repository, issue))""",
    "CREATE TABLE IF NOT EXISTS landing_clock (released_at REAL NOT NULL)",
    f"INSERT INTO landing_clock SELECT {NOW} WHERE NOT EXISTS (SELECT 1 FROM landing_clock)",
    f"""CREATE TRIGGER IF NOT EXISTS landing_released AFTER DELETE ON landing_slot WHEN OLD.held = 1
    BEGIN UPDATE landing_clock SET released_at = {NOW}; END""",
    f"""CREATE TRIGGER IF NOT EXISTS landing_restored AFTER UPDATE OF held ON landing_slot
    WHEN OLD.held = 1 AND NEW.held = 0 BEGIN UPDATE landing_clock SET released_at = {NOW}; END""",
    "CREATE UNIQUE INDEX IF NOT EXISTS landing_slot_holder ON landing_slot (held) WHERE held = 1",
    """CREATE TRIGGER IF NOT EXISTS landing_slot_forget AFTER DELETE ON tickets
    BEGIN DELETE FROM landing_slot WHERE repository = OLD.repository AND issue = OLD.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS landing_slot_leave AFTER UPDATE OF state, blocked ON tickets
    WHEN NEW.blocked IS NOT NULL OR NEW.state NOT IN ('push', 'landing')
    BEGIN DELETE FROM landing_slot WHERE repository = NEW.repository AND issue = NEW.issue; END""",
)


class LandingRounds(LandingModes, LandingBatches):
    def take_landing_slot(self, current):
        with self._transaction(immediate=True):
            if current.state != "push" or current.blocked or not self.match_unleased_round(current):
                return False
            mode = self.landing_mode(current.repository)
            if mode["mode"] != "serial" or mode["phase"] != "steady" and (*current.key, True) not in self.landing_slot():
                return False
            self._connection.execute("INSERT OR IGNORE INTO landing_slot (repository, issue, ready_at) VALUES (?, ?, ?)",
                                     (*current.key, current.updated_at))
            first = self._connection.execute("SELECT repository, issue FROM landing_slot "
                                             "ORDER BY held DESC, ready_at, issue LIMIT 1").fetchone()
            if tuple(first) != current.key:
                return False
            self._connection.execute("UPDATE landing_slot SET held = 1, held_at = ? "
                                     "WHERE repository = ? AND issue = ? AND held = 0", (self._clock(), *current.key))
            return True

    def serial_turn(self, current):
        if current.state == "landing" and current.landing_base is None:
            self.settle_landing(current, "push")
            return False
        return current.state != "push" or self.take_landing_slot(current)

    def release_landing_slot(self, repo, issue):
        if not repo:
            return
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM landing_slot WHERE repository = ? AND issue = ?", (repo, issue))

    def landing_slot(self):
        return [(row["repository"], row["issue"], bool(row["held"])) for row in self._connection.execute(
            "SELECT repository, issue, held FROM landing_slot ORDER BY held DESC, ready_at, issue")]

    def landing_snapshot(self, repo):
        rows = self._connection.execute(
            "SELECT issue, held_at, released_at FROM landing_slot CROSS JOIN landing_clock "
            "WHERE repository = ? ORDER BY held DESC, ready_at, issue", (repo,)).fetchall()
        return {row["issue"]: row["held_at"] for row in rows}, rows[0]["released_at"] if rows else None

    def record_round_failure(self, current, failure):
        with self._transaction(immediate=True):
            if self.ticket_round(*current.key) != current:
                return False
            self._connection.execute("UPDATE tickets SET failure = ? WHERE repository = ? AND issue = ?",
                                     (failure, *current.key))
            return True

    record_metadata_preparation = record_round_failure

    def record_landing_push(self, current):
        with self._transaction(immediate=True):
            self._connection.execute("UPDATE tickets SET updated_at = ? WHERE repository = ? AND issue = ? "
                                     "AND head_sha = ?", (self._clock(), *current.key, current.head_sha))

    def enter_landing(self, current, state, *, head=None, base=None, notes=None, clear_hold=False):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self._connection.execute(
                "UPDATE tickets SET state = ?, head_sha = ?, reviewed_sha = ?, landing_base = ?, "
                "notes = ?, updated_at = ?, ci_rounds = ci_rounds + ?, failure = ?, blocked = ? "
                "WHERE repository = ? AND issue = ?",
                (state, head or current.head_sha, current.head_sha, base, notes, self._clock(),
                 int(state == "landing_retry"), None if state == "landing_retry" else current.failure,
                 None if clear_hold else current.blocked, *current.key),
            )
            return True

    def settle_landing(self, current, state, *, notes=None, blocked=None, failure=None):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self._connection.execute(
                "UPDATE tickets SET state = ?, notes = ?, blocked = ?, updated_at = ?, landing_base = ?, "
                "ci_rounds = ci_rounds + ?, failure = ? "
                "WHERE repository = ? AND issue = ?",
                (state, notes, blocked, self._clock(), None if state == "push" else current.landing_base,
                 int(state == "landing_retry" and blocked is None and not str(notes).startswith(GATE_ROUND)),
                 failure if state == "landing_retry" or failure is not None else current.failure,
                 *current.key),
            )
            return True

    def keep_round_context(self, previous):
        self._connection.execute("UPDATE tickets SET head_sha = ?, source = ?, notes = ?, failure = ? "
                                 "WHERE repository = ? AND issue = ?",
                                 (previous.head_sha, previous.source, previous.notes, previous.failure, *previous.key))

    def refresh_gate_round(self, current, notes, failure):
        with self._transaction(immediate=True):
            if self.ticket_round(*current.key) != current:
                return None
            self._connection.execute("UPDATE tickets SET notes = ?, failure = ? WHERE repository = ? AND issue = ?",
                                     (notes, failure, *current.key))
            return self.ticket_round(*current.key)

    def open_round_lease(self, current, session, *, managed, base, stage="Coding"):
        with self._transaction(immediate=True):
            sources = {"fix": "review", "landing_retry": "landing", "ci_failed": "ci"}
            gate = current.state == "landing_retry" and str(current.notes).startswith(GATE_ROUND)
            source = "gate" if gate else current.source if current.state == "coding" else sources.get(current.state)
            if (current.state not in sources and not (current.state == "coding" and current.blocked)
                    or not self.match_unleased_round(current)):
                return any(lease.issue == current.issue and lease.role == "coder" and lease.session == session
                           for lease in self.list_leases())
            if base is None and stage != WAKING_STAGE:
                raise SessionMismatch("round launch has no verified starting commit")
            self.open_lease(current.issue, "coder", repository=current.repository, stage=stage,
                            session=session, managed=managed, log="started", base=base)
            self._connection.execute("UPDATE tickets SET state = 'coding', blocked = NULL, source = ?, updated_at = ?, "
                                     "resume_rounds = resume_rounds + ? WHERE repository = ? AND issue = ?",
                                     (source, self._clock(), int(current.state == "coding" and not ticket_capacity.deferred(current)), *current.key))
            return True

    def set_operator_digest(self, digest):
        with self._transaction(immediate=True):
            self._connection.execute("DELETE FROM operator_auth")
            if digest:
                self._connection.execute("INSERT INTO operator_auth VALUES (?)", (digest,))

    def operator_digest(self):
        row = self._connection.execute("SELECT digest FROM operator_auth").fetchone()
        return row[0] if row else ""

    def take_force_slot(self, current):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                raise RuntimeError("ticket has a lease or its round changed")
            rows = self.landing_slot()
            if any(held and (repo, issue) != current.key for repo, issue, held in rows):
                raise RuntimeError("another ticket holds the landing slot")
            previous = next((held for repo, issue, held in rows if (repo, issue) == current.key), None)
            self._connection.execute(
                "INSERT INTO landing_slot (repository, issue, ready_at, held, held_at) VALUES (?, ?, ?, 1, ?) "
                "ON CONFLICT(repository, issue) DO UPDATE SET held = 1, held_at = COALESCE(held_at, excluded.held_at)",
                (*current.key, current.updated_at, self._clock()))
            return previous

    def restore_force_slot(self, current, previous):
        with self._transaction(immediate=True):
            if previous is None:
                self.release_landing_slot(*current.key)
            elif not previous:
                self._connection.execute("UPDATE landing_slot SET held = 0, held_at = NULL WHERE repository = ? AND issue = ?",
                                         current.key)
