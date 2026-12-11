"""Find external card changes with conditional Project Items REST reads."""

import re
from http.client import HTTPException
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from .quota import PollUnavailable

PAGES = 10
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

    def _request(self, path, tag=None):
        return self._quota.request("rest", "card_scan", lambda: self._transport.rest(path, tag))

    def _read(self):
        if self._endpoint is None:
            owner = self._request(f"/users/{self._owner}")
            if owner.status != 200 or not isinstance(owner.data, dict):
                raise PollUnavailable("GitHub project owner unavailable")
            kind = {"User": "users", "Organization": "orgs"}.get(owner.data.get("type"))
            if kind is None:
                raise PollUnavailable("GitHub project owner type unavailable")
            self._endpoint = f"/{kind}/{self._owner}/projectsV2/{self._board}/items"

        params = {"per_page": 100, "q": f"repo:{self._repository} is:issue"}
        pages, stamps = {}, {}
        for _ in range(PAGES):
            path = f"{self._endpoint}?{urlencode(params)}"
            if path in pages:
                raise PollUnavailable("GitHub project items did not advance the cursor")
            pages[path] = self._page(path)
            _, batch, cursor = pages[path]
            stamps.update(batch)
            if cursor is None:
                self._pages = pages
                return stamps
            params["after"] = cursor
        raise PollUnavailable("GitHub Project has more cards than one scan reads")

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
