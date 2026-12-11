from fleet.finish import merged
from fleet.loop.run.inputs import _line, ticket_kind
from fleet.store.outcomes import due_closes, record_closes


def settle_closes(store, repo, rows):
    closed = {row["number"]: row for row in rows if row.get("state") == "closed"}
    landed = {number: merged(row.get("pull_request") or {}) for number, row in closed.items()}
    record_closes(store, repo, [
        (number, ticket_kind(closed[number].get("body")), _line(closed[number].get("body"), "Skills"), landed[number])
        for number in due_closes(store, repo, landed)])
