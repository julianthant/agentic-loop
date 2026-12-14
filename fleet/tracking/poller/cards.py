"""Find external card changes with conditional Project Items REST reads."""

import re
from http.client import HTTPException
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .delta import RECONCILE
from .quota import PollUnavailable

PROJECT = """
query CardProbe($owner: String!, $board: Int!) {
  owner: repositoryOwner(login: $owner) {
    ... on ProjectV2Owner { projectV2(number: $board) { updatedAt } }
  }
  rateLimit { cost }
}
"""
PAGES = 10
PAGES_PER_CYCLE = 2
NEXT = re.compile(r'<([^<>]+)>;\s*rel="next"')


class CardScan:
    def __init__(self, project, transport, quota):
        self._repository = project["repository"]
        self._owner = quote(self._repository.split("/")[0], safe="")
        self._repository_url = f"https://api.github.com/repos/{self._repository}".casefold()
        self._board = project["board"]
        self._transport = transport
        self._quota = quota
        self._endpoint = None
        self._pages = {}
        self._pending = None
        self._stamps = None
        self._updated = None
        self._reconcile_at = 0

    def _probe(self):
        variables = {"owner": self._repository.split("/")[0], "board": self._board}
        reply = self._quota.request("graphql", "card_probe", lambda: self._transport.graphql(PROJECT, variables))
        if reply.status != 200 or reply.data.get("errors"):
            return None
        stamp = reply.data["data"]["owner"]["projectV2"]["updatedAt"]
        return stamp if isinstance(stamp, str) and stamp else None

    def changed(self, start):
        """Issue numbers whose card was added, edited or removed since the last scan; none on the first."""
        if self._pending is None:
            try:
                updated = self._probe()
            except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
                updated = None
            if updated and updated == self._updated and start < self._reconcile_at:
                return set()
            self._pending = updated, {}, {}
        updated, pages, stamps = self._pending
        try:
            if not self._read(pages, stamps):
                return set()
        except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
            self._pending = None
            return set()
        self._pending = None
        self._pages = pages
        self._updated = updated
        self._reconcile_at = start + RECONCILE
        before, self._stamps = self._stamps, stamps
        if before is None:
            return set()
        return {number for number in before.keys() | stamps.keys() if before.get(number) != stamps.get(number)}

    def _request(self, path, tag=None):
        return self._quota.request("rest", "card_scan", lambda: self._transport.rest(path, tag))

    def _read(self, pages, stamps):
        if self._endpoint is None:
            owner = self._request(f"/users/{self._owner}")
            if owner.status != 200 or not isinstance(owner.data, dict):
                raise PollUnavailable("GitHub project owner unavailable")
            kind = {"User": "users", "Organization": "orgs"}.get(owner.data.get("type"))
            if kind is None:
                raise PollUnavailable("GitHub project owner type unavailable")
            self._endpoint = f"/{kind}/{self._owner}/projectsV2/{self._board}/items"

        params = {"per_page": 100, "q": f"repo:{self._repository} is:issue"}
        if pages:
            params["after"] = next(reversed(pages.values()))[2]
        for _ in range(PAGES_PER_CYCLE):
            path = f"{self._endpoint}?{urlencode(params)}"
            if path in pages:
                raise PollUnavailable("GitHub project items did not advance the cursor")
            pages[path] = self._page(path)
            _, batch, cursor = pages[path]
            stamps.update(batch)
            if cursor is None:
                return True
            params["after"] = cursor
            if len(pages) >= PAGES:
                raise PollUnavailable("GitHub Project has more cards than one scan reads")
        return False

    def _page(self, path):
        cached = self._pages.get(path)
        tag = cached[0] if cached is not None else None
        reply = self._request(path, tag)
        if reply.status == 304 and tag:
            return cached
        if reply.status != 200 or not isinstance(reply.data, list):
            raise PollUnavailable("GitHub REST card scan failed")
        stamps = {}
        for item in reply.data:
            content = item.get("content") or {}
            if (item.get("content_type") == "Issue"
                    and str(content.get("repository_url", "")).casefold() == self._repository_url):
                stamps[content["number"]] = (item["updated_at"], item["archived_at"])
        match = NEXT.search(reply.headers.get("link", ""))
        cursor = None
        if match:
            after = parse_qs(urlsplit(match[1]).query).get("after", [])
            if len(after) != 1:
                raise PollUnavailable("GitHub project items returned an invalid cursor")
            cursor = after[0]
        return reply.headers.get("etag"), stamps, cursor
