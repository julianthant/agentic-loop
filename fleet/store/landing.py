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
            self._connection.execute(
                "UPDATE tickets SET state = ?, notes = ?, blocked = ?, updated_at = ?, landing_base = ?, "
                "ci_rounds = ci_rounds + ?, failure = ? "
                "WHERE repository = ? AND issue = ?",
                (state, notes, blocked, self._clock(), None if state == "push" else current.landing_base,
                 int(state == "landing_retry" and not str(notes).startswith(GATE_ROUND)),
                 failure if state == "landing_retry" else current.failure,
                 *current.key),
            )
            return True
