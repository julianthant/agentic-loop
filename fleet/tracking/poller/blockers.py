import logging

from fleet.github.blockers import WRITER, receipt, receipts, remove_blocker
from fleet.github.client import GitHub
from fleet.github.tickets import TicketRefused, ticket_lines, ticket_refs

LOG = logging.getLogger(__name__)

STATE = """
query BlockerState($owner: String!, $name: String!, $number: Int!, $before: String, $events: String, $automatic: Boolean!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      id state body
      blockedBy(first: 100) { nodes { id number state repository { nameWithOwner } } }
      timelineItems(last: 100, before: $events, itemTypes: [BLOCKED_BY_ADDED_EVENT]) {
        nodes { ... on BlockedByAddedEvent { id blockingIssue { id } } }
        pageInfo { hasPreviousPage startCursor }
      }
      comments(last: 100, before: $before) @include(if: $automatic) {
        nodes { body author { ... on Node { id } } } pageInfo { hasPreviousPage startCursor }
      }
    }
  }
  rateLimit { cost }
}
"""


class DeferredSync(Exception):
    pass


def _ref(link):
    return link["repository"]["nameWithOwner"].casefold(), link["number"]


def _declared(body, repo):
    try:
        lines = ticket_lines(body or "")
        return {(name.casefold(), number) for name, number in ticket_refs(lines, repo).get("Blocked by", ())}
    except TicketRefused:
        return None


def _history(read, variables):
    events, comments = {}, set()
    page_vars = variables.copy()
    tip = None
    while True:
        issue = read(STATE, page_vars)["repository"]["issue"]
        if not issue:
            raise TicketRefused("Blocker target not found")
        timeline = issue["timelineItems"]
        page = issue["comments"] if variables["automatic"] else None
        if tip is None:
            tip = (issue["id"], timeline["nodes"])
            links = issue["blockedBy"]["nodes"]
        elif issue["id"] != tip[0] or issue["blockedBy"]["nodes"] != links:
            LOG.warning("Issue #%s: blocker links changed during the history read", variables["number"])
            if variables["automatic"]:
                raise DeferredSync
            return tip, events, comments, []
        for event in reversed(timeline["nodes"]):
            if event["blockingIssue"]:
                events.setdefault(event["blockingIssue"]["id"], event["id"])
        if page:
            comments.update((node["body"], node["author"]["id"]) for node in page["nodes"] if node["author"])
        older = False
        for key, connection in (("events", timeline), ("before", page)):
            if connection is None:
                continue
            info = connection["pageInfo"]
            if info["hasPreviousPage"]:
                cursor = info["startCursor"]
                if not cursor or cursor == page_vars[key]:
                    raise TicketRefused("Blocker history did not advance")
                page_vars[key] = cursor
                older = True
        if not older:
            return tip, events, comments, links


def unblock(github, read, repo, number, candidates, *, automatic=False):
    owner, name = repo.split("/")
    variables = {"owner": owner, "name": name, "number": number, "before": None, "events": None,
                 "automatic": automatic}
    removed = set()
    with receipts(github, repo, number) as journal:
        if not candidates:
            return removed
        tip, events, comments, links = _history(read, variables)
        if automatic and candidates - {_ref(link) for link in links}:
            LOG.warning("%s#%s: blocker missing from live links, retrying", repo, number)
            raise DeferredSync
        for link in links:
            ref = _ref(link)
            if ref not in candidates:
                continue
            event = events.get(link["id"])
            writer = journal.state["writers"].get(event)
            if automatic and (not writer or (receipt(event), writer) not in comments):
                LOG.warning("%s#%s: kept %s#%s, no matching Fleet receipt for the latest add", repo, number, *ref)
                continue
            author = github.graphql(WRITER, {})["viewer"]["id"]
            fresh = read(STATE, variables)["repository"]["issue"]
            if (not fresh or (automatic and fresh["state"] != "OPEN")
                    or (fresh["id"], fresh["timelineItems"]["nodes"]) != tip):
                LOG.warning("%s#%s: kept %s#%s, issue or blocker history changed", repo, number, *ref)
                if automatic:
                    raise DeferredSync
                break
            if automatic:
                declared = _declared(fresh["body"], repo)
                if declared is None or ref in declared:
                    LOG.warning("%s#%s: kept %s#%s, live body does not confirm removal", repo, number, *ref)
                    raise DeferredSync
            if any(node["id"] == link["id"] and _ref(node) == ref and (not automatic or node["state"] == "OPEN")
                   for node in fresh["blockedBy"]["nodes"]):
                remove_blocker(journal, fresh["id"], link, event, author)
                removed.add(ref)
            elif automatic:
                LOG.warning("%s#%s: kept %s#%s, open link changed", repo, number, *ref)
                raise DeferredSync
    return removed


def sync(repo, row, relations, read, has_receipt):
    links = relations["blocked_by"]
    declared = _declared(row.get("body"), repo)
    missing = set()
    if row.get("state") == "open" and declared is not None:
        missing = {_ref(link) for link in links if link["state"] == "OPEN"} - declared
    if not has_receipt:
        for ref in missing:
            LOG.warning("%s#%s: kept %s#%s, no Fleet receipt in the issue feed", repo, row["number"], *ref)
        return relations
    removed = unblock(GitHub(), read, repo, row["number"], missing, automatic=True)
    return relations | {"blocked_by": [link for link in links if _ref(link) not in removed]}
