import json

from .questions import PROVISIONAL


def open_questions(store):
    found = {}
    for row in store._connection.execute(
            """SELECT questions.id, questions.issue, questions.asked_at FROM questions
               JOIN leases USING (issue, role, dispatch)
               WHERE role = 'coder' AND answer IS NULL AND id NOT LIKE ? ORDER BY asked_at, id""", (PROVISIONAL,)):
        found.setdefault(row["issue"], {})[row["id"]] = row["asked_at"]
    return found


def woken(store, lease, reason):
    now = store._clock()
    marker = json.dumps({"park": lease.park_id, "reason": reason})
    harness = "json_set(COALESCE(harness, '{}'), '$.wait_clock', json(?))" if reason else "COALESCE(harness, ?)"
    with store._transaction():
        return store._connection.execute(
            f"""UPDATE leases SET harness = {harness}, updated_at = ?, prompted_at = ?
                WHERE issue = ? AND role = 'coder' AND dispatch = ? AND terminal = ?""",
            (marker if reason else None, now, now, lease.issue, lease.session.dispatch,
             lease.session.terminal)).rowcount == 1
