import json
from uuid import uuid4

UNSENT = "json_type(harness, '$.turn.answer_prompt') = 'null'"


class AnswerPrompts:
    def queue_ruling(self, lease, ruling):
        return self._connection.execute(
            f"""UPDATE leases SET updated_at = ?, prompted_at = NULL,
                harness = json_set(harness, '$.turn.answer_prompt', NULL, '$.turn.answer_ruling', json(?))
                WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
                AND json_extract(harness, '$.turn.phase') = 'idle' AND NOT COALESCE({UNSENT}, 0)""",
            (self._clock(), json.dumps(ruling), lease.issue, lease.role, lease.session.dispatch,
             lease.session.terminal)).rowcount

    def claim_answer_prompt(self, lease):
        now = self._clock()
        with self._transaction():
            if self._owned_write(lease, "prompted_at = ?, harness = json_set(harness, '$.turn.answer_prompt', ?)",
                                 (now, now), f" AND updated_at = ? AND {UNSENT}", (lease.updated_at,)):
                self._mark_ruling(lease, add=True)
                return now

    def retry_answer_prompt(self, lease, sent):
        with self._transaction():
            if self._owned_write(lease, "prompted_at = NULL, harness = json_set(harness, '$.turn.answer_prompt', NULL)",
                                 (), " AND prompted_at = ? AND json_type(harness, '$.turn.answer_prompt') IS NOT NULL",
                                 (sent,)):
                self._mark_ruling(lease, add=False)

    def _mark_ruling(self, lease, *, add):
        ruling = ((lease.harness or {}).get("turn") or {}).get("answer_ruling")
        state = self.backstop(lease.issue, lease.session.tier)
        if ruling is None or not (wait := state.get("wait")):
            return
        ruled = [key for key in wait.get("ruled", []) if key != ruling] + [ruling] * add
        self._connection.execute("UPDATE backstop SET state = ? WHERE issue = ? AND tier = ?",
                                 (json.dumps(state | {"wait": wait | {"ruled": ruled}}), lease.issue,
                                  lease.session.tier))

    def note_step(self, issue, role, dispatch, terminal, text):
        with self._transaction():
            self._connection.execute(
                "UPDATE leases SET harness = json_set(COALESCE(harness, '{}'), '$.step', json(?)) "
                "WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?",
                (json.dumps({"id": uuid4().hex, "text": text, "at": self._clock()}), issue, role, dispatch, terminal))
