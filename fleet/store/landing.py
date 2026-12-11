import json

from .authors import record_session_base

GATE_ROUND = "Gate round: "
GATE_DONE = "Gate round handed back."


class LandingRounds:
    def record_landing_write(self, current, receipt):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self._connection.execute("UPDATE tickets SET landing_write = ? WHERE repository = ? AND issue = ?",
                                     (receipt, *current.key))
            return True

    def record_landing_push(self, current):
        with self._transaction(immediate=True):
            self._connection.execute("UPDATE tickets SET updated_at = ? WHERE repository = ? AND issue = ? "
                                     "AND head_sha = ?", (self._clock(), *current.key, current.head_sha))

    def enter_landing(self, current, state, *, head=None, base=None, notes=None):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self._connection.execute(
                "UPDATE tickets SET state = ?, head_sha = ?, reviewed_sha = ?, landing_base = ?, "
                "notes = ?, updated_at = ?, ci_rounds = ci_rounds + ?, failure = ? WHERE repository = ? AND issue = ?",
                (state, head or current.head_sha, current.head_sha, base, notes, self._clock(),
                 int(state == "landing_retry"), None if state == "landing_retry" else current.failure, *current.key),
            )
            return True

    def settle_landing(self, current, state, *, notes=None, blocked=None, failure=None):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            stored_failure = failure if state == "landing_retry" else current.failure
            if state == "landing_retry" and str(notes).startswith(GATE_ROUND):
                stored_failure = preserve_gate_attempts(current.failure, stored_failure)
            self._connection.execute(
                "UPDATE tickets SET state = ?, notes = ?, blocked = ?, updated_at = ?, landing_base = ?, "
                "ci_rounds = ci_rounds + ?, failure = ? "
                "WHERE repository = ? AND issue = ?",
                (state, notes, blocked, self._clock(), None if state == "push" else current.landing_base,
                 int(state == "landing_retry" and not str(notes).startswith(GATE_ROUND)),
                 stored_failure,
                 *current.key),
            )
            return True

    def keep_gate_round(self, previous):
        self._connection.execute("UPDATE tickets SET head_sha = ?, source = 'gate', notes = ?, failure = ? "
                                 "WHERE repository = ? AND issue = ?",
                                 (previous.head_sha, previous.notes, previous.failure, *previous.key))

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
            self.open_lease(current.issue, "coder", repository=current.repository, stage=stage, session=session, managed=managed, log="started")
            record_session_base(self, current.issue, session.dispatch, base)
            failure = next_gate_attempt(current.failure) if gate else current.failure
            self._connection.execute("UPDATE tickets SET state = 'coding', blocked = NULL, source = ?, updated_at = ?, "
                                     "failure = ?, resume_rounds = resume_rounds + ? WHERE repository = ? AND issue = ?",
                                     (source, self._clock(), failure, int(current.state == "coding"), *current.key))
            return True


def preserve_gate_attempts(previous, failure):
    try:
        old = json.loads(previous) if previous else {}
        new = json.loads(failure) if failure else {}
    except ValueError:
        return failure
    if isinstance(old, dict) and isinstance(new, dict) and type(old.get("attempts")) is int and old["attempts"] >= 0:
        new["attempts"] = old["attempts"]
        return json.dumps(new)
    return failure


def next_gate_attempt(failure):
    try:
        record = json.loads(failure) if failure else {}
    except ValueError:
        record = {}
    if not isinstance(record, dict):
        record = {}
    count = record.get("attempts", 0)
    record["attempts"] = count + 1 if type(count) is int and count >= 0 else 1
    return json.dumps(record)
