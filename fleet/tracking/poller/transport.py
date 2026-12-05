"""Authenticated HTTP transport for the GitHub poller."""

import json
from dataclasses import dataclass
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict
    data: object

    def __post_init__(self):
        object.__setattr__(self, "headers", {key.lower(): value for key, value in self.headers.items()})


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHubTransport:
    def __init__(self, token):
        if not token:
            raise ValueError("GitHub polling requires authentication")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "fleet",
        }
        self._opener = build_opener(NoRedirects())

    def rest(self, path, etag):
        headers = {"If-None-Match": etag} if etag else {}
        return self._request(path, headers)

    def graphql(self, query, variables):
        body = json.dumps({"query": query, "variables": variables}).encode()
        return self._request("/graphql", {"Content-Type": "application/json"}, body)

    def _request(self, path, headers, body=None):
        request = Request("https://api.github.com" + path, body, self._headers | headers)
        try:
            response = self._opener.open(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            status, headers = response.code, dict(response.headers.items())
            if status == 304:
                return Response(status, headers, None)
            raw = response.read()
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            data = None
        return Response(status, headers, data)
