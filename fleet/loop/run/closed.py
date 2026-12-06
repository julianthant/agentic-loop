"""Reconcile leftover leases and merged worktrees off the loop's check thread."""

from functools import partial

from fleet.finish import finish_card, finish_card_changes, merged
from fleet.finish.cleanup import clean_worktrees, worktree_leftovers
from fleet.loop.decide import decide
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.release import release
from fleet.store import open_project


def check_closed(project, rows, leases, actions, jobs, tracking, orcas, pending, log):
    repo = project.repository
    closed = {row["number"] for row in rows if row.get("state") == "closed"}
    known = {row["number"] for row in rows}
    candidates = {action.issue for action in actions if action.issue in closed}
    candidates.update(lease.issue for lease in leases if lease.issue not in known)
    candidates.update(row["number"] for row in rows if row["number"] in closed and needs_finish(row))
    candidates.update(number for repository, number in pending.copy() if repository == repo)
    records = []
    for number in sorted(candidates):
        key = (repo, "closed", number)
        work = partial(reconcile, project, number, jobs, tracking, orcas, pending, log)
        state = "started" if jobs.submit(key, work) else jobs.state(key)
        for action in actions:
            if action.issue == number and number in closed:
                records.append({"repository": repo, "issue": number, "role": action.role,
                                "kind": action.kind, "attempt": action.attempt, "tier": action.tier,
                                "state": state})
    return closed, records


def reconcile(project, number, jobs, tracking, orcas, pending, log):
    repo = project.repository
    key = (repo, number)
    row = tracking.issue(repo, number)
    if row.get("state") != "closed":
        pending.discard(key)
        return
    with advisor_lock(repo, number):
        with open_project(project.database) as store:
            leases = {lease.role: lease for lease in store.list_leases() if lease.issue == number}
        if jobs.state((repo, "start", number, "coder", 0)) == "running" or any(
            jobs.state((repo, "restart", number, lease.role, lease.restarts + 1)) == "running"
            for lease in leases.values()
        ):
            pending.add(key)
            return
        if not leases and key not in pending and not needs_finish(row):
            return
        pending.add(key)
        ticket, _ = read_ticket(row)
        for action in decide([ticket], leases.values(), 0):
            lease = leases[action.role]
            release(orcas[lease.session.host], project, lease)
        with open_project(project.database) as store:
            if any(lease.issue == number for lease in store.list_leases()):
                return
    pull = row.get("pull_request") or {}
    if merged(pull):
        finish_closed(project, row, pull, tracking, orcas, log)
    pending.discard(key)


def needs_finish(row):
    card = row.get("card")
    return card is not None and merged(row.get("pull_request") or {}) and any(finish_card_changes(card))


def finish_closed(project, row, pull, tracking, orcas, log):
    repo, number = project.repository, row["number"]
    pull = tracking.pulls(repo).get(str(pull["number"]), pull)
    head = pull.get("head") or {}
    branch = head.get("ref")
    if not branch or not head.get("sha"):
        raise TrackingError(f"tracking has no merged pull request head for {repo}#{number}")
    heads = tracking.heads(repo)
    for host in project.hosts:
        orca = orcas[host]
        found = worktree_leftovers(orca, repo, [pull], heads, branch)
        for message, _ in clean_worktrees(orca, found, act=True):
            log(f"fleet loop: {repo}#{number}: {message}")
    if (card := row.get("card")) is not None:
        finish_card(partial(tracking.write_card, repo, number), card)
