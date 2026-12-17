import json
from collections import defaultdict
from hashlib import sha256

from fleet.ticket_plan import identity


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def tickets(rows):
    return {row["number"]: row["fleet_ticket"] for row in rows if row.get("fleet_ticket")}


def queue(plans):
    leader = {f"#{member}": number for number, ticket in plans.items() for member in ticket["issues"]}
    followers = defaultdict(set)
    for number, plan in plans.items():
        for blocker in plan["blockers"]:
            if blocker in leader:
                followers[leader[blocker]].add(number)

    def order(number):
        pending, seen = [number], set()
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                pending.extend(followers.get(node, ()))
        return -plans[number]["priority"], -len(seen), number

    return sorted((number for number, plan in plans.items() if plan["selected"] and plan["status"] == "ready"), key=order)


def apply_selection(rows, snapshot):
    _, mode, choices = snapshot
    plans = tickets(rows)
    for number, ticket in plans.items():
        saved, selected, priority = choices.get(number, (None, False, 0))
        current = saved is not None and saved == digest(identity(ticket))
        ticket.update(selected=selected and current, priority=priority if current else 0, rank=None)
    if mode == "running":
        for rank, leader in enumerate(queue(plans), 1):
            plans[leader]["rank"] = rank
    for row in rows:
        if row.get("state") != "open":
            continue
        plan = plans.get(row["number"])
        if plan is None and not row.get("start_problem"):
            row["start_problem"] = "No executable ticket in the current plan."
        elif plan is not None and plan["rank"] is None and not row.get("start_problem"):
            row["start_problem"] = (f"Project is {mode}." if mode != "running" else
                                    "Activate this ticket in Roadmap." if not plan["selected"] else
                                    f"Ticket is {plan['status']}.")
    return plans


def selection_view(rows, snapshot):
    revision, mode, _ = snapshot
    plans = apply_selection(rows, snapshot)
    return {"revision": digest([revision, mode, plans]), "mode": mode,
            "tickets": {str(n): {key: t[key] for key in ("selected", "priority", "rank")} for n, t in plans.items()}}


def edit(plans, body):
    if body.keys() == {"revision", "mode"} and body["mode"] in ("running", "paused", "stopped"):
        return []
    scope, number = body.get("scope"), body.get("number")
    fields = body.keys() - {"revision", "scope", "number"}
    if (scope not in ("ticket", "feature", "milestone") or type(number) is not int or number <= 0
            or not (fields == {"selected"} and type(body["selected"]) is bool
                    or fields == {"priority"} and scope == "ticket" and type(body["priority"]) is int
                    and 0 <= body["priority"] <= 9)):
        raise ValueError("Choose a ticket, feature or milestone and an activation state, or a ticket priority from 0 to 9.")
    changes = []
    for leader, ticket in plans.items():
        if (leader if scope == "ticket" else ticket[scope]) == number:
            changes.append((leader, digest(identity(ticket)), body.get("selected", ticket["selected"]),
                            body.get("priority", ticket["priority"])))
    if not changes:
        raise ValueError("This selection is no longer in the plan.")
    return changes
