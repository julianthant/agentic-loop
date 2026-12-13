import json
from uuid import uuid4

from .questions import ASKER

UNSENT = "json_type(harness, '$.turn.answer_prompt') = 'null'"
WAITING = "COALESCE(json_extract(harness, '$.turn.answers_waiting'), 0)"
QUEUE_ANSWER = f"""CASE WHEN {UNSENT} THEN json_set(harness, '$.turn.answers_waiting', {WAITING} + 1)
    ELSE json_set(harness, '$.turn.answer_prompt', NULL) END"""


class AnswerPrompts:
    def note_answer(self, sender, *, wake=True):
        return self._connection.execute(f"""
            UPDATE leases SET updated_at = ?, prompted_at = NULL, harness = CASE
                WHEN NOT ? OR role != 'coder' OR json_extract(harness, '$.turn.phase') IS NOT 'idle' THEN harness
                WHEN json_extract(harness, '$.turn.answer_ruling') IS NOT NULL
                THEN json_remove(json_set(harness, '$.turn.answer_prompt', NULL), '$.turn.answer_ruling')
                ELSE {QUEUE_ANSWER} END
            WHERE {ASKER}""", (self._clock(), wake, sender)).rowcount

    def queue_ruling(self, lease, ruling):
        return self._connection.execute(
            f"""UPDATE leases SET updated_at = ?, prompted_at = NULL,
                harness = json_set(harness, '$.turn.answer_prompt', NULL, '$.turn.answer_ruling', json(?))
                WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?
                AND json_extract(harness, '$.turn.phase') = 'idle' AND NOT COALESCE({UNSENT}, 0)""",
            (self._clock(), json.dumps(ruling), lease.issue, lease.role, lease.session.dispatch,
             lease.session.terminal)).rowcount

    def claim_answer_prompt(self, lease):
        now, token = self._clock(), uuid4().hex
        with self._transaction():
            if self._owned_write(lease, "prompted_at = ?, harness = json_set(harness, '$.turn.answer_prompt', "
                                 f"CASE WHEN {WAITING} > 0 THEN NULL ELSE ? END, '$.turn.answers_waiting', "
                                 f"MAX({WAITING} - 1, 0), '$.turn.answer_claim', ?)", (now, now, token),
                                 f" AND updated_at = ? AND {UNSENT}", (lease.updated_at,)):
                ruling = ((lease.harness or {}).get("turn") or {}).get("answer_ruling")
                if ruling is not None:
                    self._change_claims(lease, lambda claims: claims | {token: ruling})
                return token

    def retry_answer_prompt(self, lease, token):
        ruling = ((lease.harness or {}).get("turn") or {}).get("answer_ruling")
        restored = QUEUE_ANSWER if ruling is None else "json_set(harness, '$.turn.answer_prompt', NULL)"
        with self._transaction():
            self._owned_write(lease, f"prompted_at = NULL, harness = {restored}", (),
                              " AND json_extract(harness, '$.turn.answer_claim') = ?", (token,))
            self._change_claims(lease, lambda claims: {key: value for key, value in claims.items() if key != token})

    def _change_claims(self, lease, change):
        state = self.backstop(lease.issue, lease.session.tier)
        if not (wait := state.get("wait")):
            return
        before = wait.get("claims", {})
        claims = change(before)
        dropped = set(before.values()) - set(claims.values())
        ruled = [key for key in wait.get("ruled", []) if key not in dropped and key not in claims.values()]
        ruled += list(dict.fromkeys(claims.values()))
        self._connection.execute("UPDATE backstop SET state = ? WHERE issue = ? AND tier = ?",
                                 (json.dumps(state | {"wait": wait | {"ruled": ruled, "claims": claims}}),
                                  lease.issue, lease.session.tier))

    def note_step(self, issue, role, dispatch, terminal, text):
        with self._transaction():
            self._connection.execute(
                """UPDATE leases SET harness = CASE WHEN json_extract(harness, '$.turn.answer_ruling') IS NULL
                       THEN json_set(COALESCE(harness, '{}'), '$.step', json(:step))
                       ELSE json_remove(json_set(harness, '$.step', json(:step)), '$.turn.answer_prompt',
                                        '$.turn.answer_ruling', '$.turn.answer_claim') END
                   WHERE issue = :issue AND role = :role AND dispatch = :dispatch AND terminal = :terminal""",
                {"step": json.dumps({"id": uuid4().hex, "text": text, "at": self._clock()}), "issue": issue,
                 "role": role, "dispatch": dispatch, "terminal": terminal})
