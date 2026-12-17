from contextlib import closing

from .database import connect


def full(database, issue, limit, pending=()):
    if limit is None:
        return False
    with closing(connect(database, read_only=True)) as project:
        active = {row[0] for row in project.execute("SELECT issue FROM tickets UNION SELECT issue FROM leases")}
    active.update(slot[1] for slot in pending if slot and slot[0] == database)
    return issue not in active and len(active) >= limit
