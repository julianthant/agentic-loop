import re

from fleet.github.tickets import owned_pathspecs
from fleet.loop.decide import TICKET_TYPES
from fleet.loop.run.followups import is_investigation
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.ticket_plan import identity, local, managed, plan_tickets, proposal, tracking_kind


def group_paths(members):
    scopes = [owned_pathspecs(row.get("body")) for row in members]
    if len(members) == 1 or not any(re.search(r"(?mi)^\s*Owned paths:", row.get("body") or "") for row in members):
        return scopes[0]
    if not all(scopes):
        raise TrackingError("Every member of a scoped group needs its own writable Owned paths list")
    return list(dict.fromkeys(path for scope in scopes for path in scope))


def check_members(members):
    routing = set()
    for row in members:
        ticket, info = read_ticket(row)
        if ticket.type not in TICKET_TYPES:
            raise TrackingError(f"#{ticket.issue} must be a Task or Bug")
        if len(members) > 1 and is_investigation(info.body):
            raise TrackingError("Keep investigations in separate tickets")
        routing.add((ticket.tier, info.kind, info.gate))
    if len(routing) != 1:
        raise TrackingError("Grouped issues must agree on Tier, Kind and Gate")
    return group_paths(members)


def verify_group(tracking, repo, leader, plan, *, starting=False, pull=None):
    read = tracking.start_issue if starting else tracking.fresh_issue
    parent = read(repo, plan["feature"]) if plan["feature"] is not None else None
    members = [leader, *(read(repo, number) for number in plan["issues"][1:])]
    snapshot = {row["number"]: row for row in tracking.issues(repo)} if starting or plan["batch_label"] else {}
    if starting:
        current = snapshot.get(leader["number"], {})
        if current.get("start_problem") or (current.get("assignment") or current.get("planned")) != plan:
            raise TrackingError("The GitHub group no longer matches the assigned ticket")
    rows = [parent] if parent else []
    known = set(plan["issues"])
    for ref in (parent or {}).get("sub_issues") or []:
        if plan["batch_label"] and local(repo, ref) and ref.get("state") == "OPEN" and ref["number"] not in known:
            rows.append(snapshot[ref["number"]] if ref["number"] in snapshot else read(repo, ref["number"]))
    for row in members:
        if row.get("assignment") and row["assignment"] != plan:
            raise TrackingError("Another ticket owns a member of this group")
        if not starting and row is leader:
            card = row.get("card") or {}
            if (card.get("status") or {}).get("name") in ("Active", "In Progress", "Waiting", "Blocked"):
                row = row | {"card": card | {"status": {"name": "Todo"}}}
            row = row | {"leases": [], "round": None}
        if not starting:
            linked = row.get("pull_request") or {}
            expected = pull
            if expected is None and (linked.get("head") or {}).get("ref") == plan["branch"]:
                expected = linked["number"]
            for ref in row.get("pull_requests") or ():
                if ref["state"] == "OPEN" and (not local(repo, ref) or ref["number"] != expected):
                    raise TrackingError("A member is linked to a different pull request")
            row = row | {"pull_requests": [ref for ref in row.get("pull_requests") or () if ref["state"] != "OPEN"]}
        rows.append(row)
    tickets = [ticket for ticket in plan_tickets(repo, rows) if leader["number"] in ticket["issues"]]
    if len(tickets) != 1 or identity(tickets[0]) != plan or tickets[0]["status"] != "ready":
        raise TrackingError("Check the feature, members, holds and blockers before advancing this ticket")
    return check_members(members)


def attach_plans(repo, issues, *, stale=False):
    assigned = {}
    for ticket in plan_tickets(repo, issues.values(), stale=stale):
        leader = ticket["issues"][0]
        members = [issues[number] for number in ticket["issues"]]
        if any(row.get("assignment") for row in members):
            for row in members:
                if row.get("assignment"):
                    assigned[row["number"]] = ticket
                else:
                    row["start_problem"] = "A sibling is already assigned. Wait for its ticket to finish."
                    row["fleet_ticket"] = proposal(repo, issues.get(ticket["feature"]), [row], None) | {
                        "feature": ticket["feature"], "milestone": ticket["milestone"], "status": "check",
                        "reasons": [row["start_problem"]], "blockers": ticket["blockers"], "pulls": ticket["pulls"]}
            continue
        issues[leader]["fleet_ticket"] = ticket
        if not any(managed(row) for row in members):
            ticket["branch"] = read_ticket(members[0])[1].branch
            continue
        for row in members[1:]:
            row["start_problem"] = f"Start the shared ticket on #{leader}."
        if ticket["status"] == "ready":
            try:
                check_members(members)
            except TrackingError as error:
                ticket["status"] = "check"
                ticket["reasons"].append(str(error))
        if ticket["status"] != "ready":
            issues[leader]["start_problem"] = f"Ticket #{leader} is {ticket['status']}."
        else:
            issues[leader]["planned"] = identity(ticket)
    for number, row in issues.items():
        if not (plan := row.get("assignment")):
            if row.get("state") == "open" and (kind := tracking_kind(row)):
                row["tracking_ticket"] = kind
            continue
        leader = plan["issues"][0]
        if number != leader:
            row["start_problem"] = f"Already assigned to #{leader}."
        elif row["state"] == "open":
            current = assigned.get(number)
            if current and identity(current) == plan:
                row["fleet_ticket"] = current | {"status": "active" if current["status"] == "ready" else current["status"]}
            else:
                reason = f"GitHub changed after dispatch. Restore the assigned issues and labels for #{leader}."
                row["start_problem"] = reason
                row["fleet_ticket"] = plan | {"status": "check", "reasons": [reason], "blockers": [], "pulls": []}
