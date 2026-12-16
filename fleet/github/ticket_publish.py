from fleet.github.cards import CardWriter
from fleet.github.labels import ensure_label
from fleet.github.tickets import (
    TicketFailed, TicketRefused, _add_blockers, _add_card, _land_labels,
    milestone_number, resolve_issues, ticket_refs,
)
from fleet.loop.escalation import TRUSTED

MANUAL_STATE = """
id number url title body state authorAssociation issueType { name } milestone { number state }
parent { id }
labels(first: 100) { nodes { name } pageInfo { hasNextPage } }
blockedBy(first: 100) { nodes { id } pageInfo { hasNextPage } }
projectItems(first: 100, includeArchived: true) {
  nodes { id isArchived project { id }
    status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
  }
  pageInfo { hasNextPage }
}
"""
ATTACH = """
mutation AddSubIssue($parent: ID!, $child: ID!) {
  addSubIssue(input: {issueId: $parent, subIssueId: $child}) { subIssue { id } }
}
"""


def initialize_status(github, project, item):
    def read_card(item_id, field):
        response = github._card_read(item_id, field)
        card = response.data["data"]["node"]
        if (not card or card["project"]["id"] != project or card["isArchived"]
                or card["current"] not in (None, {"name": "Todo"})):
            raise TicketRefused("card changed before publication")
        return response

    CardWriter(read_card, github._card_mutate)(item, "status", "Todo")


def inspect_issue(issue, project, expected, parent_id, blocker_ids, labels, *, complete=False):
    if (issue["state"] != "OPEN" or issue["title"] != expected["title"]
            or issue["body"].replace("\r\n", "\n").rstrip() != expected["body"].rstrip()
            or (issue["issueType"] or {}).get("name") != expected["type"]):
        raise TicketRefused("issue is closed or its title, body or type differs from the brief")
    milestone = issue["milestone"] or {}
    if milestone.get("number") != expected["milestone"] or milestone.get("state") != "OPEN":
        raise TicketRefused("issue milestone differs or is closed")
    if any(issue[key].get("pageInfo", {}).get("hasNextPage") for key in ("labels", "blockedBy", "projectItems")):
        raise TicketRefused("cannot verify a partial list of labels, blockers or cards")
    parent = (issue["parent"] or {}).get("id")
    blockers = {node["id"] for node in issue["blockedBy"]["nodes"]}
    routes = {node["name"] for node in issue["labels"]["nodes"]
              if node["name"].casefold().startswith(("tier:", "kind:"))}
    if parent != parent_id and (parent or complete):
        raise TicketRefused("native parent differs from the brief")
    if blockers - blocker_ids or complete and blockers != blocker_ids:
        raise TicketRefused("native blockers differ from the brief")
    if routes - set(labels) or complete and routes != set(labels):
        raise TicketRefused("routing labels differ from the brief")
    cards = [card for card in issue["projectItems"]["nodes"] if card["project"]["id"] == project]
    if len(cards) > 1 or cards and (cards[0]["isArchived"] or cards[0]["status"] not in (None, {"name": "Todo"})):
        raise TicketRefused("existing card is archived, duplicated or has a conflicting status")
    return cards[0] if cards else None, routes


def publish_manual(github, repo, board, milestones, title, body, fields, role, labels, resume):
    milestone = milestone_number(milestones, fields["Milestone"])
    expected = {"title": title, "body": body, "milestone": milestone, "type": role}
    links = ticket_refs(fields, repo)
    parent = links.get("Parent", [None])[0]
    blockers = links.get("Blocked by", [])
    refs = links.get("Parent", []) + blockers
    unique = {(name.casefold(), number) for name, number in refs}
    if (len(unique) != len(refs) or any(number <= 0 for _, number in refs)
            or (repo.casefold(), resume) in unique):
        raise TicketRefused("links must be distinct positive issue references other than the ticket itself")

    def read(number):
        project, rows, issue, repository = resolve_issues(
            github, repo, board, refs, number, selection=MANUAL_STATE, manual=True)
        if number is not None and issue["number"] != number:
            raise TicketRefused("GitHub returned a different issue number")
        if parent and (rows[parent]["state"] != "OPEN" or (rows[parent]["issueType"] or {}).get("name") != "Feature"):
            raise TicketRefused("Parent must name an open Feature")
        if any(rows[ref]["state"] != "OPEN" for ref in blockers):
            raise TicketRefused("Blocked by must name open issues")
        if "Standalone" in fields and ((repository or {}).get("viewerPermission") not in ("ADMIN", "MAINTAIN", "WRITE")
                                       or issue and issue["authorAssociation"] not in TRUSTED):
            raise TicketRefused("standalone approval requires a trusted author and repository write access")
        ids = {ref: row["id"] for ref, row in rows.items()}
        if len(set(ids.values())) != len(ids) or issue and issue["id"] in ids.values():
            raise TicketRefused("duplicate or self-referential native links")
        return project, ids, issue

    project, ids, issue = read(resume)
    checks = (project, expected, ids.get(parent), {ids[ref] for ref in blockers}, labels)
    if issue:
        _, landed = inspect_issue(issue, *checks)
        created_labels = None
    done = []

    def verify():
        current, linked, row = read(issue["number"])
        if current != project or linked != ids or row["id"] != issue["id"]:
            raise TicketRefused("project or issue identity changed during publication")
        return inspect_issue(row, *checks, complete=True)[0]

    try:
        if issue is None:
            for name in labels:
                ensure_label(github, repo, name)
            created = github.rest("POST", f"repos/{repo}/issues", expected | ({"labels": list(labels)} if labels else {}))
            issue = {"id": created["node_id"], "number": created["number"], "url": created["html_url"],
                     "parent": None, "blockedBy": {"nodes": []}}
            done.append("issue")
            created_labels = created.get("labels") or []
            landed = {label["name"] for label in created_labels}
        if labels:
            if set(labels) - landed:
                _land_labels(github, repo, issue["number"], created_labels, labels)
            done.append("label")
        if parent and not issue["parent"]:
            github.graphql(ATTACH, {"parent": ids[parent], "child": issue["id"]})
            done.append("parent")
        _add_blockers(github, issue, blockers, ids, done.append)
        card = verify()
        if not card:
            item = _add_card(github, project, issue["id"])
            done.append("card")
        else:
            item = card["id"]
        if role != "Feature" and (not card or not card["status"]):
            initialize_status(github, project, item)
            done.append("status")
        card = verify()
        if not card or card["id"] != item or role != "Feature" and not card["status"]:
            raise TicketRefused("GitHub did not confirm the project card or status")
    except (RuntimeError, KeyError, TypeError, ValueError) as error:
        raise TicketFailed(str(error) or type(error).__name__, issue, done) from error
    return {"number": issue["number"], "url": issue["url"]}
