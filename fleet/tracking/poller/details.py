"""Read card fields and issue links only for new or changed REST issues."""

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
CONNECTIONS = {"projectItems": CARD, "subIssues": LINK, "blockedBy": LINK}


def _connection(name, after=""):
    return f"{name}(first: 100{after}) {{ nodes {{ {CONNECTIONS[name]} }} pageInfo {{ hasNextPage endCursor }} }}"


FIELDS = " ".join(_connection(name) for name in CONNECTIONS) + f"""
pullRequests: closedByPullRequestsReferences(first: 20, includeClosedPrs: true, orderByState: true) {{
  nodes {{ {LINK} url }}
}}
"""
BATCH = f"""
query IssueDetails($ids: [ID!]!) {{
  nodes(ids: $ids) {{ ... on Issue {{ id parent {{ {LINK} }} {FIELDS} }} }}
  rateLimit {{ cost }}
}}
"""


class IssueDetails:
    def __init__(self, project, transport, quota):
        self._board = project["board"]
        self._owner = project["repository"].split("/")[0].casefold()
        self._transport = transport
        self._quota = quota
        self._ready = {}
        self._card_revisions = {}

    def refresh(self, rows, requested=None):
        requested = requested or {}
        self._card_revisions = {number: revision for number, revision in self._card_revisions.items()
                                if number in rows}
        self._ready = {number: (row, details) for number, (row, details) in self._ready.items()
                       if rows.get(number) == row}
        pending = [(number, row) for number, row in rows.items() if number not in self._ready or number in requested]
        error = None
        for start in range(0, len(pending), BATCH_SIZE):
            batch = pending[start:start + BATCH_SIZE]
            try:
                nodes = self._batch([row["node_id"] for _, row in batch])
            except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                error = "GitHub issue details batch unavailable"
                break
            for (number, row), node in zip(batch, nodes, strict=True):
                try:
                    details = self._details(row["node_id"], node)
                    if number in requested:
                        self._card_revisions[number] = requested[number]
                    if number in self._card_revisions:
                        details["card_revision"] = self._card_revisions[number]
                    self._ready[number] = row, details
                except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                    error = "GitHub issue details incomplete"
        return {number: detail for number, (_, detail) in self._ready.items()}, error

    def read(self, row):
        id_ = row["node_id"]
        return self._details(id_, self._batch([id_])[0])

    def _request(self, query, variables):
        reply = self._quota.request("graphql", lambda: self._transport.graphql(query, variables))
        if reply.status != 200 or not isinstance(reply.data, dict):
            raise PollUnavailable(f"GitHub GraphQL returned HTTP {reply.status} or invalid data")
        return reply.data

    def _batch(self, ids):
        body = self._request(BATCH, {"ids": ids})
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

    def _details(self, id_, node):
        if not isinstance(node, dict) or node.get("id") != id_:
            raise PollUnavailable("GitHub GraphQL omitted an issue")
        cards = [card for card in self._collect(id_, "projectItems", node["projectItems"])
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
            "sub_issues": self._collect(id_, "subIssues", node["subIssues"]),
            "blocked_by": self._collect(id_, "blockedBy", node["blockedBy"]),
            "cards": cards,
            "pull_requests": refs,
        }

    def _collect(self, id_, name, page):
        query = f"""
        query IssueLinks($id: ID!, $cursor: String!) {{
          node(id: $id) {{ ... on Issue {{ {_connection(name, ", after: $cursor")} }} }}
          rateLimit {{ cost }}
        }}
        """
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
            body = self._request(query, {"id": id_, "cursor": cursor})
            if body.get("errors"):
                raise PollUnavailable("GitHub GraphQL connection query failed")
            page = body["data"]["node"][name]
