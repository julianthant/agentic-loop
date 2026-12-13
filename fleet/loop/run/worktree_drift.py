from time import time

from fleet.orca.prune import WorktreeDrift
from fleet.store import Decision, DecisionsStore

MARK = ":worktree-drift:"


def held_worktree(orca, accounts, repository, **target):
    try:
        path = orca.ensure_worktree(**target)
    except WorktreeDrift as drift:
        hold(accounts.path, repository, drift)
        raise
    recover(accounts.path, repository, target["issue"])
    return path


def checked_round(orca, accounts, repository, info, round_state):
    actual = orca.worktree_branch(round_state.worktree)
    if actual is not None and actual != info.branch:
        drift = WorktreeDrift(info.issue, info.branch, [actual or "a detached head"], [round_state.worktree])
        hold(accounts.path, repository, drift)
        raise drift
    recover(accounts.path, repository, info.issue)
    return round_state.worktree


def hold(path, repository, drift):
    decision = Decision(f"{repository}#{drift.issue}{MARK}{drift.branch}", "worktree", repository,
                        f"#{drift.issue} ticket worktree is on another branch",
                        f"{drift}. Fleet holds the round and creates no worktree until {drift.branch} is checked "
                        "out there again.", time())
    store = DecisionsStore(path)
    if any(row.message_id == decision.message_id and row.body == decision.body for row in store.list_decisions()):
        return
    recover(path, repository, drift.issue)
    store.add(decision)


def recover(path, repository, issue):
    store = DecisionsStore(path)
    for row in store.list_decisions():
        if row.kind == "worktree" and row.message_id.startswith(f"{repository}#{issue}{MARK}"):
            store.resolve(row.message_id)


def flags(path):
    for row in DecisionsStore(path).list_decisions():
        if row.kind == "worktree" and MARK in row.message_id:
            ticket, _, branch = row.message_id.partition(MARK)
            yield {"kind": "worktree_drift", "repository": row.sender, "issue": int(ticket.rpartition("#")[2]),
                   "condition": "worktree_drift", "branch": branch, "reason": row.body, "at": row.received_at}
