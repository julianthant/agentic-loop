CONFLICT_NOTES = "Merge base "
BASE_CONFLICT = "base conflict: waiting for a coder"
RETIRE_CONFLICT = (
    "UPDATE tickets SET state = 'ci_pending', blocked = NULL, notes = NULL, updated_at = ? "
    "WHERE issue = ? AND state = 'ci_failed' AND notes LIKE 'Merge base %'"
)


class ConflictRounds:
    def retire_round_conflict(self, current):
        with self._transaction(immediate=True):
            if (current.state != "ci_failed" or not (current.notes or "").startswith(CONFLICT_NOTES)
                    or not self.match_unleased_round(current)):
                return False
            self._connection.execute(RETIRE_CONFLICT, (self._clock(), current.issue))
            return True

    def refresh_round_notes(self, current, notes):
        with self._transaction(immediate=True):
            if current.notes != notes:
                self._connection.execute(
                    "UPDATE tickets SET notes = ?, updated_at = ? WHERE repository = ? AND issue = ? "
                    "AND head_sha = ? AND notes IS ?", (notes, self._clock(), *current.key, current.head_sha, current.notes))
            fresh = self.ticket_round(*current.key)
            return fresh if fresh and fresh.notes == notes and fresh.head_sha == current.head_sha else None
