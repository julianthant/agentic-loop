from fleet.github.blockers import receipt, remove_blocker
from fleet.github.client import GitHub
from fleet.github.tickets import TicketRefused, ticket_lines, ticket_refs

STATE = """
query BlockerState($owner: String!, $name: String!, $number: Int!, $before: String, $events: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      id state body
      blockedBy(first: 100) { nodes { id number state repository { nameWithOwner } } }
      timelineItems(last: 100, before: $events, itemTypes: [BLOCKED_BY_ADDED_EVENT]) {
        nodes { ... on BlockedByAddedEvent { id blockingIssue { id } } }
        pageInfo { hasPreviousPage startCursor }
      }
      comments(last: 100, before: $before) {
        nodes { body viewerDidAuthor } pageInfo { hasPreviousPage startCursor }
      }
    }
  }
  rateLimit { cost }
}
"""


def _ref(link):
    return link["repository"]["nameWithOwner"].casefold(), link["number"]


def _declared(body, repo):
    try:
        lines = ticket_lines(body or "")
        return {(name.casefold(), number) for name, number in ticket_refs(lines, repo).get("Blocked by", ())}
    except TicketRefused:
        return None


def unblock(github, read, repo, number, candidates, *, automatic=False):
    owner, name = repo.split("/")
    variables = {"owner": owner, "name": name, "number": number, "before": None, "events": None}
    events, comments = {}, set()
    while True:
        issue = read(STATE, variables)["repository"]["issue"]
        if not issue:
            raise TicketRefused(f"issue {repo}#{number} not found")
        if issue["state"] != "OPEN":
            return set()
        timeline, page = issue["timelineItems"], issue["comments"]
        for event in reversed(timeline["nodes"]):
            if event["blockingIssue"]:
                events.setdefault(event["blockingIssue"]["id"], event["id"])
        comments.update(node["body"] for node in page["nodes"] if node["viewerDidAuthor"])
        older = False
        for key, connection in (("events", timeline), ("before", page)):
            info = connection["pageInfo"]
            if info["hasPreviousPage"]:
                variables[key] = info["startCursor"]
                older = True
        if not older:
            break
    if automatic:
        declared = _declared(issue["body"], repo)
        if declared is None:
            return set()
        candidates = candidates - declared
    removed = set()
    for link in list(issue["blockedBy"]["nodes"]):
        ref = _ref(link)
        if ref in candidates and link["state"] == "OPEN" and link["id"] in events:
            if receipt(events[link["id"]]) in comments:
                remove_blocker(github, repo, number, issue["id"], link)
                removed.add(ref)
    return removed


def sync(repo, row, relations, read):
    links = relations["blocked_by"]
    if row.get("state") != "open" or not links:
        return relations
    declared = _declared(row.get("body"), repo)
    if declared is None:
        return relations
    missing = {_ref(link) for link in links if link["state"] == "OPEN"} - declared
    if not missing:
        return relations
    removed = unblock(GitHub(), read, repo, row["number"], missing, automatic=True)
    return relations | {"blocked_by": [link for link in links if _ref(link) not in removed]}
