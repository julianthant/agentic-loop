from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException

from .quota import PollUnavailable

CARD_FIELD = """
query CardField($item: ID!, $field: String!) {
  node(id: $item) { ... on ProjectV2Item {
    id isArchived
    current: fieldValueByName(name: $field) {
      ... on ProjectV2ItemFieldTextValue { text }
      ... on ProjectV2ItemFieldSingleSelectValue { name }
    }
    project { id field(name: $field) {
      ... on ProjectV2Field { id dataType }
      ... on ProjectV2SingleSelectField { id dataType options { id name } }
    } }
  } }
  rateLimit { cost }
}
"""

BLOCKER_RECHECK_SECONDS = 360
BATCH_SIZE = 20
LINK = "number state repository { nameWithOwner }"
CARD = """
id isArchived project { number owner { ... on Organization { login } ... on User { login } } }
status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
stage: fieldValueByName(name: "Agent state") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
step: fieldValueByName(name: "Step") { ... on ProjectV2ItemFieldTextValue { text } }
agent: fieldValueByName(name: "Agent") { ... on ProjectV2ItemFieldTextValue { text } }
area: fieldValueByName(name: "Area") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
"""


def _project_items(after=""):
    return f"projectItems(first: 100{after}) {{ nodes {{ {CARD} }} pageInfo {{ hasNextPage endCursor }} }}"


FIELDS = _project_items() + f"""
pullRequests: closedByPullRequestsReferences(first: 20, includeClosedPrs: true, orderByState: true) {{
  nodes {{ {LINK} url }}
}}
"""
CARD_PAGE = f"""
query IssueCards($id: ID!, $cursor: String!) {{
  node(id: $id) {{ ... on Issue {{ {_project_items(", after: $cursor")} }} }}
  rateLimit {{ cost }}
}}
"""


BATCH = f"""
query IssueDetails($ids: [ID!]!) {{
  nodes(ids: $ids) {{ ... on Issue {{ id parent {{ {LINK} }} {FIELDS} }} }}
  rateLimit {{ cost }}
}}
"""


def _version(row):
    updated = row.get("updated_at")
    return (row.get("node_id"), updated) if isinstance(updated, str) and updated else row


class IssueDetails:
    def __init__(self, project, transport, quota):
        self._board = project["board"]
        self._repository = project["repository"].casefold()
        self._owner = self._repository.split("/")[0]
        self._transport = transport
        self._quota = quota
        self._ready = {}
        self._links = {}
        self._card_revisions = {}

    def refresh(self, rows, reads, requested=None, *, poll_start, recheck=True):
        requested = requested or {}
        versions = {number: _version(row) for number, row in rows.items()}
        self._card_revisions = {number: revision for number, revision in self._card_revisions.items()
                                if number in rows}
        self._ready = {number: (version, details) for number, (version, details) in self._ready.items()
                       if versions.get(number) == version}
        pending = [(number, row) for number, row in rows.items()
                   if number not in self._ready
                   or (number in requested and self._card_revisions.get(number) != requested[number])]
        error = None
        for start in range(0, len(pending), BATCH_SIZE):
            batch = pending[start:start + BATCH_SIZE]
            try:
                nodes = self._batch([row["node_id"] for _, row in batch], "issue_details")
            except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                error = "GitHub issue details batch unavailable"
                break
            for (number, row), node in zip(batch, nodes, strict=True):
                try:
                    details = self._details(row["node_id"], node, "issue_details")
                    details["detail_poll_start"] = poll_start
                    if number in requested:
                        self._card_revisions[number] = requested[number]
                    if number in self._card_revisions:
                        details["card_revision"] = self._card_revisions[number]
                    self._ready[number] = versions[number], details
                except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                    error = "GitHub issue details incomplete"
        merged, links = {}, {}

        def resolve(number):
            version, details = self._ready[number]
            row = rows[number]
            key = (version, row.get("sub_issues_summary"), row.get("issue_dependencies_summary"),
                   details.get("card_revision"))
            cached = self._links.get(number)
            try:
                if cached is None or cached[0] != key:
                    relations, checked = reads.issue_links(row), poll_start
                else:
                    _, relations, checked = cached
                if row.get("state") == "open":
                    blockers, missing = self._sample_blockers(relations["blocked_by"], rows)
                    summary = row.get("issue_dependencies_summary")
                    total = summary.get("total_blocked_by") if isinstance(summary, dict) else None
                    if type(total) is int and total > len(blockers):
                        missing = True
                    stale = missing and relations.get("blocked_by_stale")
                    if missing and recheck and poll_start - checked >= BLOCKER_RECHECK_SECONDS:
                        try:
                            blockers, _ = self._sample_blockers(reads.blockers(row), rows)
                            stale = False
                        except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                            stale = True
                        checked = poll_start
                    relations = {"sub_issues": relations["sub_issues"], "blocked_by": blockers}
                    if stale:
                        relations["blocked_by_stale"] = True
                return key, relations, checked
            except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                return None

        with ThreadPoolExecutor(max_workers=8) as pool:
            for number, result in zip(self._ready, pool.map(resolve, self._ready), strict=True):
                details = self._ready[number][1]
                if result is None:
                    error = error or "GitHub issue links incomplete"
                    cached = self._links.get(number)
                    if cached is not None and cached[1]["blocked_by"]:
                        links[number] = cached
                        merged[number] = details | cached[1] | {"blocked_by_stale": True}
                    continue
                if result[1].get("blocked_by_stale"):
                    error = error or "GitHub issue links incomplete"
                links[number] = result
                merged[number] = details | result[1]
        self._links = links
        return merged, error

    def _sample_blockers(self, links, rows):
        blockers = []
        missing = False
        for link in links:
            local = link["repository"]["nameWithOwner"].casefold() == self._repository
            state = rows.get(link["number"], {}).get("state") if local else None
            if state in ("open", "closed"):
                link = link | {"state": state.upper()}
            else:
                missing = True
            blockers.append(link)
        return blockers, missing

    def read(self, row, reads, caller, cold):
        id_ = row["node_id"]
        reason = ("cold_restart" if cold else "poll_miss") if caller in ("issues", "leases") else "fresh_read"
        source = ("issue_on_demand", caller, reason)
        return self._details(id_, self._batch([id_], source)[0], source) | reads.issue_links(row)

    def _request(self, query, variables, source):
        reply = self._quota.request("graphql", source, lambda: self._transport.graphql(query, variables))
        if reply.status != 200 or not isinstance(reply.data, dict):
            raise PollUnavailable(f"GitHub GraphQL returned HTTP {reply.status} or invalid data")
        return reply.data

    def _batch(self, ids, source):
        body = self._request(BATCH, {"ids": ids}, source)
        data = body.get("data")
        nodes = data.get("nodes") if isinstance(data, dict) else None
        if not isinstance(nodes, list) or len(nodes) != len(ids):
            raise PollUnavailable("GitHub GraphQL did not return one result per requested issue")
        incomplete = set()
        for error in body.get("errors") or []:
            path = error.get("path") if isinstance(error, dict) else None
            if not isinstance(path, list) or len(path) < 2 or path[0] != "nodes":
                raise PollUnavailable("GitHub GraphQL issue details query failed")
            if type(path[1]) is not int or not 0 <= path[1] < len(nodes):
                raise PollUnavailable("GitHub GraphQL issue details query failed")
            incomplete.add(path[1])
        return [None if index in incomplete else node for index, node in enumerate(nodes)]

    def _details(self, id_, node, source):
        if not isinstance(node, dict) or node.get("id") != id_:
            raise PollUnavailable("GitHub GraphQL omitted an issue")
        cards = [card for card in self._collect_cards(id_, node["projectItems"], source)
                 if card["project"]["number"] == self._board
                 and card["project"]["owner"]["login"].casefold() == self._owner]
        refs = (node.get("pullRequests") or {}).get("nodes") or []
        if not isinstance(refs, list) or any(
            not isinstance(ref, dict) or type(ref.get("number")) is not int
            or not isinstance(ref.get("state"), str)
            or not isinstance(ref.get("repository"), dict)
            or not isinstance(ref["repository"].get("nameWithOwner"), str)
            for ref in refs
        ):
            raise PollUnavailable("GitHub GraphQL returned invalid linked pull requests")
        return {
            "parent": node["parent"],
            "cards": cards,
            "pull_requests": refs,
        }

    def _collect_cards(self, id_, page, source):
        rows, seen = [], set()
        while True:
            nodes = page["nodes"]
            if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
                raise PollUnavailable("GitHub GraphQL returned invalid connection nodes")
            rows.extend(nodes)
            has_next = page["pageInfo"]["hasNextPage"]
            if has_next is False:
                return rows
            if has_next is not True:
                raise PollUnavailable("GitHub GraphQL returned invalid page information")
            cursor = page["pageInfo"]["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise PollUnavailable("GitHub GraphQL did not advance its connection cursor")
            seen.add(cursor)
            body = self._request(CARD_PAGE, {"id": id_, "cursor": cursor}, source)
            if body.get("errors"):
                raise PollUnavailable("GitHub GraphQL connection query failed")
            page = body["data"]["node"]["projectItems"]
