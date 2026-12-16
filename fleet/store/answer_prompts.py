import json
import re
from uuid import uuid4

from .accounts import AccountsStoreError
from .errors import StoreError
from .questions import ASKER

PARK = "COALESCE(json_extract(leases.harness, '$.step.id'), 'initial')"
IDLE = "json_extract(leases.harness, '$.turn.phase') = 'idle'"
CURRENT = f"leases.role = 'coder' AND leases.issue = w.issue AND w.park = {PARK}"
WAKE = f"""(SELECT json_object('id', w.id, 'state', w.state, 'sent_at', w.sent_at)
    FROM answer_wakes w WHERE {CURRENT} AND w.active
    ORDER BY w.state = 'claimed' DESC, w.state = 'pending' DESC,
             CASE WHEN w.state = 'sent' THEN -w.id ELSE w.id END LIMIT 1)"""

MESSAGE_ID = re.compile(r"\bmsg_[\w-]+")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS answer_wakes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, issue INTEGER NOT NULL, park TEXT NOT NULL,
        source TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','claimed','sent')),
        claim TEXT UNIQUE, sent_at REAL, active INTEGER NOT NULL DEFAULT 1,
        UNIQUE(issue, park, source)
    )""",
    """CREATE TRIGGER IF NOT EXISTS release_answer_wakes AFTER DELETE ON leases WHEN OLD.role = 'coder'
       BEGIN DELETE FROM answer_wakes WHERE issue = OLD.issue; END""",
    """CREATE TRIGGER IF NOT EXISTS transfer_answer_wakes AFTER UPDATE OF dispatch, terminal ON leases
       WHEN OLD.role = 'coder' AND (OLD.dispatch, OLD.terminal) != (NEW.dispatch, NEW.terminal)
       BEGIN
           UPDATE leases SET harness = json_set(COALESCE(NEW.harness, '{}'), '$.step', json_extract(OLD.harness, '$.step'))
               WHERE issue = OLD.issue AND role = 'coder' AND json_extract(OLD.harness, '$.step.id') IS NOT NULL;
           UPDATE answer_wakes SET active = 0 WHERE issue = OLD.issue AND state = 'sent';
           UPDATE answer_wakes SET state = 'pending', claim = NULL WHERE issue = OLD.issue AND state = 'claimed';
       END""",
)


def migrate_wakes(db):
    for statement in SCHEMA:
        db.execute(statement)
    for row in db.execute(f"""SELECT leases.issue, {PARK}, harness, state FROM leases
                              LEFT JOIN backstop USING(issue, tier) WHERE role = 'coder'""").fetchall():
        issue, park, harness, state = row
        turn = json.loads(harness or "{}").get("turn") or {}
        wait = json.loads(state or "{}").get("wait") or {}
        for ruling in wait.get("ruled", []):
            db.execute("""INSERT OR IGNORE INTO answer_wakes(issue, park, source, state, active)
                          VALUES (?, ?, ?, 'sent', 0)""", (issue, park, f"ruling:{json.dumps(ruling)}"))
        if "answer_prompt" not in turn:
            continue
        sent = turn["answer_prompt"]
        ruling = turn.get("answer_ruling")
        for index in range(1 + turn.get("answers_waiting", 0)):
            source = f"ruling:{json.dumps(ruling)}" if ruling is not None else f"legacy:{index}"
            db.execute("""INSERT OR REPLACE INTO answer_wakes(issue, park, source, state, sent_at)
                          VALUES (?, ?, ?, ?, ?)""", (issue, park, source, "sent" if sent is not None else "pending", sent))
    db.execute("""UPDATE leases SET prompted_at = NULL, harness = json_remove(harness, '$.turn.answer_prompt',
                  '$.turn.answer_ruling', '$.turn.answer_claim', '$.turn.answers_waiting')
                  WHERE json_type(harness, '$.turn.answer_prompt') IS NOT NULL""")
    db.execute("UPDATE backstop SET state = json_remove(state, '$.wait.ruled', '$.wait.claims')")


def named_questions(text, questions):
    named = set(MESSAGE_ID.findall(text or ""))
    return [question for question in questions if named and named <= {question["id"], question["forward_id"]}]


def wait_question(text, questions):
    return named_questions(text, questions) if MESSAGE_ID.search(text or "") else \
        [question for question in questions if not question["passed"]][-1:]


class AnswerPrompts:
    def attention_holds(self):
        return [dict(row) for row in self._connection.execute("""
            WITH pending AS (SELECT DISTINCT issue FROM hold_operations)
            SELECT COALESCE(h.issue, p.issue) AS issue, h.kind, h.op, h.question, c.id IS NOT NULL AS closed,
                   l.dispatch IS NOT NULL AS current_owner, p.issue IS NOT NULL AS unsettled
            FROM hold_owners h FULL JOIN pending p USING (issue)
            LEFT JOIN closed_questions c ON c.id = h.question
            LEFT JOIN leases l ON l.issue = h.issue AND l.role = h.role AND l.dispatch = h.dispatch
        """)]

    def note_step(self, issue, role, dispatch, terminal, text):
        step = {"id": uuid4().hex, "text": text, "at": self._clock()}
        waiting = (text or "").replace("`", " ").strip().casefold().startswith("waiting on:")
        with self._transaction():
            written = self._connection.execute(
                """UPDATE leases SET harness = json_set(COALESCE(harness, '{}'), '$.step', json(?))
                   WHERE issue = ? AND role = ? AND dispatch = ? AND terminal = ?""",
                (json.dumps(step), issue, role, dispatch, terminal))
            if written.rowcount and role == "coder":
                self._connection.execute("""DELETE FROM answer_wakes WHERE issue = ? AND state != 'sent'
                    AND source NOT LIKE 'ruling:%'""", (issue,))
                self._connection.execute("""UPDATE answer_wakes SET state = 'pending', active = 0, claim = NULL
                    WHERE issue = ? AND state != 'sent'""", (issue,))
                self._connection.execute("""UPDATE coder_questions SET passed = 1 WHERE issue = ? AND (issue, ruling) IN
                    (SELECT issue, source FROM answer_wakes WHERE state = 'sent')""", (issue,))
                if not waiting:
                    self._connection.execute("""UPDATE coder_questions SET passed = 1 WHERE issue = ?
                        AND id IN (SELECT id FROM closed_questions)""", (issue,))
                for question in waiting and wait_question(text, self.coder_questions(issue, dispatch, terminal)) or ():
                    self._connection.execute("UPDATE coder_questions SET passed = 1 WHERE issue = ? AND rowid < ?",
                                             (issue, question["seq"]))

    def track_question(self, question, issue, dispatch, terminal):
        self._connection.execute("INSERT INTO coder_questions VALUES (?, ?, ?, ?, ?, NULL, NULL, 0)",
                                 (question, issue, dispatch, terminal, self._clock()))

    def settle_sent_question(self, question, sent):
        if sent:
            self._connection.execute("UPDATE OR REPLACE coder_questions SET id = ? WHERE id = ?", (sent, question))
        else:
            self._connection.execute("DELETE FROM coder_questions WHERE id = ?", (question,))

    def coder_questions(self, issue, dispatch, terminal):
        return [dict(row) for row in self._connection.execute(
            """SELECT rowid AS seq, id, forward_id, asked_at, passed, COALESCE((SELECT MAX(sent_at) FROM answer_wakes w
                   WHERE w.issue = q.issue AND w.source = 'question:' || q.id), 0) AS prompted_at
               FROM coder_questions q WHERE issue = ? AND dispatch = ? AND terminal = ? ORDER BY rowid""",
            (issue, dispatch, terminal))]

    def note_forwards(self, decisions):
        missing = {row["id"] for row in self._connection.execute("SELECT id FROM coder_questions WHERE forward_id IS NULL")}
        if not missing:
            return
        try:
            forwards = [(row.forward_id, row.message_id) for row in decisions.list_decisions()
                        if row.forward_id and row.message_id in missing]
        except AccountsStoreError as error:
            raise StoreError(f"Could not read forwarded questions: {error}") from error
        if forwards:
            with self._transaction():
                self._connection.executemany("UPDATE coder_questions SET forward_id = ? WHERE id = ?", forwards)

    def note_answer(self, sender, question, *, wake=True):
        updated = self._connection.execute(f"UPDATE leases SET updated_at = ?, prompted_at = NULL WHERE {ASKER}",
                                           (self._clock(), sender))
        if wake:
            self._connection.execute(f"""INSERT OR IGNORE INTO answer_wakes(issue, park, source, state, active)
                SELECT issue, {PARK}, ?, CASE WHEN {IDLE} THEN 'pending' ELSE 'sent' END, {IDLE}
                FROM leases WHERE {ASKER} AND role = 'coder' AND
                    ({IDLE} OR (json_extract(harness, '$.turn.phase') = 'generating' AND {PARK} != 'initial'))""",
                                     (f"question:{question}", sender))
        return updated.rowcount

    def answered_parks(self):
        return {row[0] for row in self._connection.execute(
            f"SELECT DISTINCT w.issue FROM answer_wakes w JOIN leases ON {CURRENT}")}

    def ruling_ids(self, lease):
        return {json.loads(row[0].removeprefix("ruling:")) for row in self._connection.execute(
            f"""SELECT source FROM answer_wakes w JOIN leases ON leases.role = 'coder' AND leases.issue = w.issue
                WHERE leases.issue = ? AND source LIKE 'ruling:%' AND (w.park = {PARK} OR w.state = 'sent' OR NOT w.active)""",
            (lease.issue,))}

    def queue_ruling(self, lease, ruling, questions=()):
        source = f"ruling:{json.dumps(ruling)}"
        self._connection.executemany("""UPDATE coder_questions SET ruling = ? WHERE id = ? AND issue = ? AND NOT EXISTS
            (SELECT 1 FROM answer_wakes w WHERE w.state = 'sent' AND w.issue = coder_questions.issue
             AND w.source = coder_questions.ruling)""",
                                     ((source, question, lease.issue) for question in questions))
        self._connection.execute(f"""INSERT OR IGNORE INTO answer_wakes(issue, park, source)
            SELECT issue, {PARK}, ? FROM leases WHERE issue = ? AND role = 'coder' AND dispatch = ?
            AND terminal = ? AND {IDLE} AND {PARK} = ?""",
            (source, lease.issue, lease.session.dispatch, lease.session.terminal, lease.park_id))

    def claim_answer_prompt(self, lease):
        if lease.role != "coder":
            return None
        token = uuid4().hex
        with self._transaction(immediate=True):
            claimed = self._connection.execute(f"""UPDATE answer_wakes SET state = 'claimed', claim = ?
                WHERE id = (SELECT w.id FROM answer_wakes w JOIN leases ON {CURRENT}
                    WHERE leases.issue = ? AND dispatch = ? AND terminal = ? AND {IDLE} AND w.park = ?
                    AND w.state = 'pending' ORDER BY w.id LIMIT 1)
                AND NOT EXISTS (SELECT 1 FROM answer_wakes WHERE issue = ? AND state = 'claimed')""",
                (token, lease.issue, lease.session.dispatch, lease.session.terminal, lease.park_id, lease.issue))
            if claimed.rowcount:
                return token

    def answer_claim_current(self, token):
        return self._connection.execute(f"""SELECT 1 FROM answer_wakes w JOIN leases ON {CURRENT}
            WHERE w.claim = ? AND w.state = 'claimed' AND w.active AND {IDLE}""", (token,)).fetchone() is not None

    def finish_answer_prompt(self, token, *, sent):
        with self._transaction():
            if sent:
                self._connection.execute("""UPDATE answer_wakes SET state = 'sent', sent_at = ?
                    WHERE claim = ? AND state = 'claimed'""", (self._clock(), token))
            else:
                self._connection.execute("""UPDATE answer_wakes SET state = 'pending', active = 1, claim = NULL
                    WHERE claim = ? AND state = 'claimed'""", (token,))


def settled_waits(decisions, since, now):
    with decisions._connect(write=False) as connection:
        return {row["settle_key"]: row["wait"] for row in connection.execute(
            "SELECT settle_key, wait FROM backstop_settlements WHERE settled_at > ? AND settled_at <= ?", (since, now))}
