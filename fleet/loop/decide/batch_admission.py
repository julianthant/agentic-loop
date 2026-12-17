from fleet.github.branches import worker_branch_problem
from fleet.loop.decide import held_or_nonwork
from fleet.store.authors import COMMIT


def ready(states):
    return sorted((state for state in states if state.state in ("push", "landing") and not state.blocked
                   and COMMIT.fullmatch(state.head_sha or "") and not worker_branch_problem(state.branch)),
                  key=lambda state: (state.updated_at, state.issue))


def eligible_ticket(state, row, ticket, info):
    lines = row["body"].splitlines()
    for label in ("Branch", "Gate", "Kind", "Owned paths"):
        if label == "Branch" and info.plan:
            continue
        fields = [line.partition(":")[2].strip() for line in lines if line.lower().startswith(label.lower() + ":")]
        if len(fields) != 1 or not fields[0].strip("` "):
            return False
    return (ticket.issue == state.issue and ticket.open and ticket.card and not held_or_nonwork(ticket)
            and isinstance(row.get("labels"), list) and isinstance(row.get("comments"), list)
            and isinstance(row.get("blocked_by"), list) and not row.get("blocked_by_stale")
            and all(link.get("state") == "CLOSED" for link in row["blocked_by"])
            and ticket.tier == state.tier and info.branch == state.branch and info.kind in ("backend", "ui"))


def matches_pull(state, pull):
    if not pull or not pull.get("id") or type(pull.get("number")) is not int or pull["number"] <= 0:
        return False
    return (pull.get("state") == "OPEN" and pull.get("headRefName") == state.branch
            and pull.get("headRefOid") == state.head_sha and "autoMergeRequest" in pull
            and (pull["autoMergeRequest"] is None or isinstance(pull["autoMergeRequest"], dict)))


def reviewed(verdict, kind, head):
    if verdict is None:
        return kind == "ui"
    return verdict.sha == head and verdict.verdict == "PUSH" and verdict.routed and bool(verdict.url)
