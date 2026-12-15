from fleet.github.tickets import task_branch_problem
from fleet.loop.decide import held_or_nonwork
from fleet.store.authors import COMMIT


def ready(states):
    return sorted((state for state in states if state.state in ("push", "landing") and not state.blocked
                   and COMMIT.fullmatch(state.head_sha or "") and not task_branch_problem(state.branch)),
                  key=lambda state: (state.updated_at, state.issue))


def eligible_ticket(state, row, ticket, info):
    return (ticket.issue == state.issue and ticket.open and ticket.card and not held_or_nonwork(ticket)
            and isinstance(row.get("labels"), list) and isinstance(row.get("comments"), list)
            and isinstance(row.get("blocked_by"), list) and not row.get("blocked_by_stale")
            and all(link.get("state") == "CLOSED" for link in row["blocked_by"])
            and info.branch == state.branch and info.kind in ("backend", "ui"))


def owns_pull(state, pull, resources):
    if not pull or not pull.get("id") or type(pull.get("number")) is not int or pull["number"] <= 0:
        return False
    for kind, name in (("pr", str(pull["number"])), ("remote_branch", state.branch)):
        owners = {item.issue for item in resources if item.kind == kind and item.identity == name}
        if owners != {state.issue}:
            return False
    return (pull.get("state") == "OPEN" and pull.get("headRefName") == state.branch
            and pull.get("headRefOid") == state.head_sha and "autoMergeRequest" in pull)


def reviewed(verdict, kind, head):
    if verdict is None:
        return kind == "ui"
    return verdict.sha == head and verdict.verdict == "PUSH" and verdict.routed and bool(verdict.url)
