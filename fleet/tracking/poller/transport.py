"""Authenticated HTTP transport for the GitHub poller."""

import json
import re
from dataclasses import dataclass
from tempfile import SpooledTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[@-Z\\-_])")
FAILURE = re.compile(
    r"\b(?:\w*(?:error|exception)\b|failed\b|fail:|traceback\b|panic:)|\bnpm err!",
    re.IGNORECASE,
)
TEST_FAILURE = re.compile(
    r"^(?:FAIL|ERROR)\b|\bFAILED\b|^Traceback\b|^\w+(?:Error|Exception)\b|^--- FAIL|\bnpm ERR!|^panic:",
)
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
LIMIT = 40
ARTIFACT_LIMIT = 512 * 1024 * 1024
LOG_LIMIT = 64 * 1024 * 1024


def failure_lines(log):
    """Return [position, rank, line] for up to 40 failure lines of each rank in the log's first 64 MiB.

    Rank 0 is a ##[error] line, 1 a test failure and 2 any other match. The first 40 by position
    are the first 40 matching lines of the log, as every rank keeps its first 40.
    """
    ranked, size = ([], [], []), 0
    for position, raw in enumerate(log):
        size += len(raw)
        if size > LOG_LIMIT:
            break
        line = ANSI.sub("", raw.decode("utf-8", errors="replace")).rstrip("\r\n")
        if not FAILURE.search(line):
            continue
        text = STAMP.sub("", line)
        rank = 0 if text.startswith("##[error]") else 1 if TEST_FAILURE.search(text) else 2
        if len(ranked[rank]) < LIMIT:
            ranked[rank].append([position, rank, line])
    return sorted(entry for entries in ranked for entry in entries)


def spool(response):
    file = SpooledTemporaryFile(max_size=16 * 1024 * 1024)
    size = 0
    while chunk := response.read(1024 * 1024):
        size += len(chunk)
        if size > ARTIFACT_LIMIT:
            file.close()
            raise ValueError("artifact larger than 512 MiB")
        file.write(chunk)
    file.seek(0)
    return file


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
        return self._download(path, failure_lines)

    def artifact(self, path):
        """Return the artifact zip as a rewound file, or a non-200 response."""
        return self._download(path, spool)

    def _download(self, path, consume):
        request = Request("https://api.github.com" + path, headers=self._headers)
        with self._open(request) as response:
            status, headers = response.code, dict(response.headers.items())
            if status == 200:
                return Response(200, headers, consume(response))
            if status != 302:
                return Response(status, headers, json_data(response.read()))
            location = response.headers.get("Location", "")
        if not log_download_url(location):
            return Response(502, headers, None)
        # The signed URL supplies its own credentials. Never send the API token to it.
        with self._open(Request(location)) as download:
            if download.code != 200:
                return Response(502, headers, None)
            return Response(200, headers, consume(download))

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
