from fleet.execution import digest, tickets
from fleet.loop.decide import HOLD_LABELS, TICKET_TYPES
from fleet.ticket_plan import identity, labels

STARTABLE = ("ready", "blocked")


def _eligible(ticket, rows):
    members = [rows.get(number) for number in ticket["issues"]]
    if ticket["status"] not in STARTABLE or any(row is None for row in members):
        return False
    parent = rows.get(ticket["feature"])
    if any(labels(row) & HOLD_LABELS for row in [*members, *([parent] if parent else [])]):
        return False
    return all((row.get("type") or {}).get("name") in TICKET_TYPES
               and (row.get("contract") or {}).get("status") == "clear" for row in members)


def _joined(old, choices, sightings):
    priorities = []
    for leader, key in {sightings[number] for number in old}:
        choice = choices.get(leader)
        if choice is None or choice[0] != key or not choice[1]:
            return None
        priorities.append(choice[2])
    return max(priorities)


def auto_selection(rows, snapshot, sightings, *, enabled=True):
    _, mode, choices = snapshot
    by_number = {row["number"]: row for row in rows}
    plans = tickets(rows)
    keys = {leader: digest(identity(ticket)) for leader, ticket in plans.items()}
    if sightings is None or not enabled:
        return [], {number: (leader, keys[leader]) for leader, ticket in plans.items() for number in ticket["issues"]}
    if mode != "running":
        return [], {}
    changes, sighted = [], {}
    for leader, ticket in plans.items():
        if not _eligible(ticket, by_number):
            continue
        key = keys[leader]
        old = [number for number in ticket["issues"] if number in sightings]
        current = choices.get(leader)
        if len(old) < len(ticket["issues"]) and (current is None or current[0] != key):
            priority = 0 if not old else _joined(old, choices, sightings)
            if priority is not None:
                changes.append((leader, key, True, priority))
        sighted |= {number: (leader, key) for number in ticket["issues"]}
    return changes, sighted
