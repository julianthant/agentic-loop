class LandingRounds:
    def enter_landing(self, current, state, *, head=None, base=None, notes=None):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self._connection.execute(
                "UPDATE tickets SET state = ?, head_sha = ?, reviewed_sha = ?, landing_base = ?, "
                "notes = ?, updated_at = ? WHERE repository = ? AND issue = ?",
                (state, head or current.head_sha, current.head_sha, base, notes, self._clock(), *current.key),
            )
            return True

    def settle_landing(self, current, state, *, notes=None, blocked=None):
        with self._transaction(immediate=True):
            if not self.match_unleased_round(current):
                return False
            self._connection.execute(
                "UPDATE tickets SET state = ?, notes = ?, blocked = ?, updated_at = ?, landing_base = ? "
                "WHERE repository = ? AND issue = ?",
                (state, notes, blocked, self._clock(), None if state == "push" else current.landing_base, *current.key),
            )
            return True
