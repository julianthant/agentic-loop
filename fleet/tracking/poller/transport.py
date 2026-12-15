import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from http.client import HTTPSConnection
from tempfile import SpooledTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .deadline import UNBOUNDED, DeadlineReached

ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[@-Z\\-_])")
FAILURE = re.compile(
    r"\b(?:\w*(?:error|exception)\b|failed\b|fail:|traceback\b|panic:)|\bnpm err!",
    re.IGNORECASE,
)
TEST_FAILURE = re.compile(
    r"^\s*(?:FAIL|ERROR)\b|\bFAILED\b|^\s*Traceback\b|^\w+(?:Error|Exception)\b|^\s*--- FAIL|\bnpm ERR!|^panic:",
)
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
LIMIT = 40
CHUNK = 64 * 1024
LINE_BYTES = 64 * 1024
ARTIFACT_LIMIT = 512 * 1024 * 1024
LOG_LIMIT = 64 * 1024 * 1024
STOPS = (DeadlineReached, TimeoutError)
ISSUE_DEADLINE = ContextVar("issue_deadline", default=UNBOUNDED)
ATTEMPT = ContextVar("attempt", default=None)


def chunks(response, deadline):
    socket = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    while True:
        seconds = deadline.timeout("the next read")
        try:
            if socket is not None:
                socket.settimeout(seconds)
        except OSError:
            pass
        chunk = response.read1(CHUNK)
        if not chunk:
            return
        yield chunk


def log_lines(stream):
    size, buffer = 0, b""
    for chunk in stream:
        size += len(chunk)
        if size > LOG_LIMIT:
            chunk = chunk[:len(chunk) - (size - LOG_LIMIT)]
        parts = (buffer + chunk).split(b"\n")
        buffer = parts.pop()[:LINE_BYTES]
        yield from (part[:LINE_BYTES] for part in parts)
        if size > LOG_LIMIT:
            raise OverflowError
    if buffer:
        yield buffer


class LogScan:
    def __init__(self, first):
        self.first, self.ranked, self.seen = first, ([], [], []), (set(), set(), set())
        self.matched = 0

    def add(self, position, raw):
        line = ANSI.sub("", raw.decode("utf-8", errors="replace")).rstrip("\r")
        text = STAMP.sub("", line)
        rank = 0 if text.startswith("##[error]") else 1 if TEST_FAILURE.search(text) else 2
        if rank == 2 and not FAILURE.search(line):
            return False
        if self.first:
            self.ranked[0].append([position, rank, line])
            return len(self.ranked[0]) == LIMIT
        key = text.removeprefix("##[error]").strip()
        if key not in self.seen[rank] and len(self.ranked[rank]) < LIMIT:
            self.seen[rank].add(key)
            self.ranked[rank].append([position, rank, line])
        return all(len(entries) == LIMIT for entries in self.ranked)


def failure_lines(stream, first=False):
    scan, stopped, final = LogScan(first), None, True
    try:
        for position, raw in enumerate(log_lines(stream)):
            if scan.add(position, raw):
                break
    except OverflowError:
        stopped = f"log longer than {LOG_LIMIT // 1024 // 1024} MiB; only its start was read"
    except STOPS as error:
        stopped, final = f"log read stopped early: {error or type(error).__name__}", False
    return {"lines": sorted(entry for entries in scan.ranked for entry in entries), "stopped": stopped,
            "final": final}


def spool(stream):
    file = SpooledTemporaryFile(max_size=16 * 1024 * 1024)
    size = 0
    for chunk in stream:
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


class Attempt:
    def __init__(self):
        self.connected = False
        self.failure = None

    def failed(self, error):
        if not self.connected and self.failure is None:
            self.failure = error


class Connection(HTTPSConnection):
    def connect(self):
        attempt = ATTEMPT.get()
        try:
            super().connect()
        except OSError as error:
            if attempt is not None:
                attempt.failed(error)
            raise
        if attempt is not None:
            attempt.connected = True


class Connections(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(Connection, req, context=self._context)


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
        self._opener = build_opener(NoRedirects(), Connections())

    def rest(self, path, etag, deadline=UNBOUNDED):
        headers = {"If-None-Match": etag} if etag else {}
        return self._request(path, headers, deadline=deadline)

    def graphql(self, query, variables):
        body = json.dumps({"query": query, "variables": variables}).encode()
        return self._request("/graphql", {"Content-Type": "application/json"}, body)

    def job_log(self, path, deadline=UNBOUNDED, first=False):
        return self._download(path, lambda response: failure_lines(chunks(response, deadline), first), deadline)

    def artifact(self, path, deadline=UNBOUNDED):
        return self._download(path, lambda response: spool(chunks(response, deadline)), deadline)

    def _download(self, path, consume, deadline):
        request = Request("https://api.github.com" + path, headers=self._headers)
        with self._open(request, deadline) as response:
            status, headers = response.code, dict(response.headers.items())
            if status == 200:
                return Response(200, headers, consume(response))
            if status != 302:
                return Response(status, headers, json_data(b"".join(chunks(response, deadline))))
            location = response.headers.get("Location", "")
        if not log_download_url(location):
            return Response(502, headers, None)
        with self._open(Request(location), deadline) as download:
            if download.code != 200:
                return Response(502, headers, None)
            return Response(200, headers, consume(download))

    def _request(self, path, headers, body=None, deadline=UNBOUNDED):
        if deadline is UNBOUNDED:
            deadline = ISSUE_DEADLINE.get()
        request = Request("https://api.github.com" + path, body, self._headers | headers)
        response = self._open(request, deadline)
        with response:
            status, headers = response.code, dict(response.headers.items())
            body = None if status == 304 else response.read() if deadline is UNBOUNDED else b"".join(
                chunks(response, deadline))
        return Response(status, headers, None if body is None else json_data(body))

    def _open(self, request, deadline):
        try:
            return self._opener.open(request, timeout=deadline.timeout("connecting to GitHub"))
        except HTTPError as error:
            return error
