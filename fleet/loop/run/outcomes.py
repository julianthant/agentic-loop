from fleet.finish import merged
from fleet.loop.run.inputs import _line, ticket_kind
from fleet.store import StoreError
from fleet.store.outcomes import due_closes, record_closes


def settle_closes(store, repo, rows, log):
    closed = {row["number"]: row for row in rows if row.get("state") == "closed"}
    landed = {number: merged(row.get("pull_request") or {}) for number, row in closed.items()}
    try:
        record_closes(store, repo, [
            (number, ticket_kind(closed[number].get("body")), _line(closed[number].get("body"), "Skills"), landed[number])
            for number in due_closes(store, repo, landed)])
    except StoreError as error:
        log(f"fleet loop: {repo}: outcomes not recorded: {error}")
