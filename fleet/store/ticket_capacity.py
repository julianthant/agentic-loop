from contextlib import closing

from .database import connect

WAITING = "Waiting on: Fleet project capacity (handoff saved)"


def deferred(state):
    return state is not None and state.state == "coding" and state.blocked == WAITING


def active(states, leases):
    return {issue for issue, state in states.items() if not deferred(state)} | {lease.issue for lease in leases}


def full(database, issue, limit, pending=()):
    if limit is None:
        return False
    with closing(connect(database, read_only=True)) as project:
        used = {row[0] for row in project.execute(
            "SELECT issue FROM tickets WHERE state != 'coding' OR blocked IS NOT ? UNION SELECT issue FROM leases",
            (WAITING,))}
    used.update(slot[1] for slot in pending if slot and slot[0] == database)
    return issue not in used and len(used) >= limit
