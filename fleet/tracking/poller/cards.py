"""Find cards changed outside Fleet by watching the Project's item timestamps."""

from http.client import HTTPException

from .quota import PollUnavailable

PAGES = 10
ITEMS = """
query CardScan($owner: String!, $board: Int!, $cursor: String) {
  repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $board) {
    items(first: 100, after: $cursor) {
      nodes { updatedAt isArchived content { ... on Issue { number repository { nameWithOwner } } } }
      pageInfo { hasNextPage endCursor }
    }
  } } }
  rateLimit { cost }
}
"""


class CardScan:
    def __init__(self, project, transport, quota):
        self._repository = project["repository"]
        self._variables = {"owner": self._repository.split("/")[0], "board": project["board"]}
        self._transport = transport
        self._quota = quota
        self._stamps = None

    def changed(self):
        """Issue numbers whose card was added, edited or removed since the last scan; none on the first."""
        try:
            stamps = self._read()
        except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
            return set()
        before, self._stamps = self._stamps, stamps
        if before is None:
            return set()
        return {number for number in before.keys() | stamps.keys() if before.get(number) != stamps.get(number)}

    def _read(self):
        stamps, cursor = {}, None
        for _ in range(PAGES):
            reply = self._quota.request("graphql", "card_scan", lambda: self._transport.graphql(
                ITEMS, self._variables | {"cursor": cursor}
            ))
            if reply.status != 200 or not isinstance(reply.data, dict) or reply.data.get("errors"):
                raise PollUnavailable("GitHub GraphQL card scan failed")
            page = reply.data["data"]["repositoryOwner"]["projectV2"]["items"]
            for item in page["nodes"]:
                content = item.get("content") or {}
                if content.get("repository", {}).get("nameWithOwner") == self._repository:
                    stamps[content["number"]] = (item["updatedAt"], item["isArchived"])
            if not page["pageInfo"]["hasNextPage"]:
                return stamps
            cursor = page["pageInfo"]["endCursor"]
        raise PollUnavailable("GitHub Project has more cards than one scan reads")
