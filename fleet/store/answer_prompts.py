import json


class AnswerPrompts:
    def claim_answer_prompt(self, lease):
        now = self._clock()
        if self._owned_write(lease, "prompted_at = ?, harness = json_set(harness, '$.turn.answer_prompt', ?)",
                             (now, now), " AND updated_at = ? AND json_type(harness, '$.turn.answer_prompt') = 'null'",
                             (lease.updated_at,)):
            return now

    def retry_answer_prompt(self, lease, sent):
        self._owned_write(lease, "prompted_at = NULL, harness = json_set(harness, '$.turn.answer_prompt', NULL)",
                          (), " AND prompted_at = ? AND json_type(harness, '$.turn.answer_prompt') IS NOT NULL", (sent,))

    def note_step(self, issue, role, dispatch, terminal, text):
        with self._transaction():
            self._connection.execute(
                "UPDATE leases SET harness = json_set(COALESCE(harness, '{}'), '$.step', json(?)) "
                "WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?",
                (json.dumps({"text": text, "at": self._clock()}), issue, role, dispatch, terminal))
