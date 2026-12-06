"""Authenticated HTTP transport for the GitHub poller."""

import json
import re
from dataclasses import dataclass
from itertools import islice
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[@-Z\\-_])")
FAILURE = re.compile(
    r"\b(?:\w*(?:error|exception)\b|failed\b|fail:|traceback\b|panic:)|\bnpm err!",
    re.IGNORECASE,
)


def first_errors(log):
    lines = (ANSI.sub("", line.decode("utf-8", errors="replace")).rstrip("\r\n") for line in log)
    return list(islice((line for line in lines if FAILURE.search(line)), 40))


def json_data(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError):
        return None


def log_download_url(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == "https" and re.fullmatch(
        r"[a-z0-9-]+\.(?:blob\.core\.windows\.net|actions\.githubusercontent\.com)", parsed.netloc,
    )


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

    def job_log(self, path):
        request = Request("https://api.github.com" + path, headers=self._headers)
        with self._open(request) as response:
            status, headers = response.code, dict(response.headers.items())
            if status == 200:
                return Response(200, headers, first_errors(response))
            if status != 302:
                return Response(status, headers, json_data(response.read()))
            location = response.headers.get("Location", "")
        if not log_download_url(location):
            return Response(502, headers, None)
        # The signed URL supplies its own credentials. Never send the API token to it.
        with self._open(Request(location)) as download:
            if download.code != 200:
                return Response(502, headers, None)
            return Response(200, headers, first_errors(download))

    def _request(self, path, headers, body=None):
        request = Request("https://api.github.com" + path, body, self._headers | headers)
        response = self._open(request)
        with response:
            status, headers = response.code, dict(response.headers.items())
            data = None if status == 304 else json_data(response.read())
        return Response(status, headers, data)

    def _open(self, request):
        try:
            return self._opener.open(request, timeout=5)
        except HTTPError as error:
            return error
