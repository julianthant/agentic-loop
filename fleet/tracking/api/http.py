import json
import re
from hashlib import sha256
from shutil import copyfileobj
from http.client import HTTPException
from math import isfinite
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from secrets import compare_digest
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit

from fleet.config.project import WORKFLOW_FILE
from fleet.github.cards import CARD_FIELDS, CardRateLimited, CardWriteError
from fleet.store import StoreError
from fleet.store.accounts import AccountsStoreError
from fleet.tracking.poller import IssueReadTimeout, issue_deadline
from fleet.tracking.poller.deadline import Deadline, DeadlineReached
from fleet.tracking.poller.quota import CARD_ORIGIN, BudgetReached, PollUnavailable

from .checks import check_result
from .ci_errors import ARTIFACT_BUDGET_SECONDS, ARTIFACTS_BUDGET_SECONDS, artifact_name, ci_errors, commit_sha, cursor
from .ci_skips import write_ci_skip
from .custody import read_custody, write_custody
from .events import Observer
from .execution import execution_settings
from .health import health
from .holds import card_arguments, write_field
from .leases import write_lease
from .outcomes import read_outcomes
from .page import page_token_for, serve_static
from .runner import BODY_LIMIT, read_runner, write_runner
from .state import APIError
from .test_slots import write_test_slot
from .worker_settings import worker_settings

JOB_READS = {"jobs": "Run ID", "job-errors": "Job ID", "artifacts": "Run ID"}
PROJECT_READS = {"issues", "issue-lookup", "milestones", "pulls", "runs", "workflow", "heads", "leases", "ci-errors", "artifact", "custody", "outcomes", *JOB_READS}
QUERIES = {"health": set(), "roadmap-health": set(), "issue-lookup": {"repo", "number", "title", "prefix"}, "ci-errors": {"repo", "sha", "cursor"},
           "artifacts": {"repo", "number", "name"}, "events": {"repo", "since", "limit"},
           "issues": {"repo", "number", "fresh", "comments"}, "runs": {"repo", "sha", "fresh"}, "workflow": {"repo", "name"}, "runner": {"repo", "sha", "run", "log", "state"},
           "outcomes": {"repo", "since"}}
GLOBAL_READS = {"projects", "status", "loop", "accounts", "decisions", "test-slots"}
CHECK_WRITES = {f"{kind}/{action}" for kind in ("loop",) for action in ("check", "result")}
HANDLERS = 8
QUEUE_SECONDS = 10

def parse_target(target):
    try:
        path = urlsplit(target)
    except ValueError:
        raise APIError(400, "Invalid request target") from None
    if path.scheme or path.netloc or not path.path.startswith("/api/"):
        raise APIError(404, "Unknown route")
    try:
        query = parse_qs(path.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
    except ValueError:
        raise APIError(400, "Invalid repo or number query") from None
    route = path.path.removeprefix("/api/")
    allowed = QUERIES.get(route, {"repo", "number"})
    if query.keys() - allowed or any(len(values) != 1 for values in query.values()):
        raise APIError(400, "Invalid repo or number parameter")
    return route, query.pop("repo", [None])[0], {key: values[0] for key, values in query.items()}

def issue_number(raw, label="Issue number"):
    if type(raw) is int:
        raw = str(raw)
    if not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", raw) or int(raw) >= 2**63:
        raise APIError(400, f"{label} must be a positive integer")
    return int(raw)


def make_server(address, tracking, *, token=None, operator_digest=None, host_names=(), page=None, roadmap_only=False):
    host, _ = address
    ip = ip_address(host)
    if ip.version != 4:
        raise ValueError("The tracking server requires an IPv4 bind address")
    loopback = ip.is_loopback
    if not loopback and not token:
        raise ValueError("A remote bind requires an API token")

    observer, slots, queue_seconds = Observer(tracking), BoundedSemaphore(HANDLERS), QUEUE_SECONDS

    class Server(ThreadingHTTPServer):
        request_queue_size = 128

        def serve_forever(self, poll_interval=0.5):
            observer.thread.start()
            try:
                super().serve_forever(poll_interval)
            finally:
                observer.stop.set()
                tracking.events.wake()
                observer.thread.join()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def check_host_origin(self):
            port = self.server.server_port
            names = {host, *(name.lower() for name in host_names)}
            if loopback:
                names.add("localhost")
            allowed = {f"{name}:{port}" for name in names}
            if port == 80:
                allowed.update(names)
            headers = self.headers.get_all("Host", [])
            if len(headers) != 1 or headers[0].lower() not in allowed:
                raise APIError(400, "Invalid Host header")
            origins = self.headers.get_all("Origin", [])
            if origins and origins not in ([f"http://{headers[0]}"], [f"https://{headers[0]}"]):
                raise APIError(403, "Origin must match the service")

        def authorize(self):
            self.check_host_origin()
            if token and not compare_digest(self.headers.get("Authorization", "").encode(),
                                            f"Bearer {token}".encode()):
                raise APIError(401, "API token required")

        def authorize_operator(self):
            values = self.headers.get_all("X-Fleet-Operator-Token", [])
            supplied = values[0].encode() if len(values) == 1 else b""
            if (not operator_digest or not supplied.strip() or compare_digest(supplied, (token or "").encode())
                    or not compare_digest(sha256(supplied).hexdigest().encode(), operator_digest.encode())):
                raise APIError(403, "A separate operator token is required")

        def send_json(self, body, status=200, reason=None):
            payload = json.dumps(body, allow_nan=False).encode()
            self.send_response(status, reason)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (ConnectionError, TimeoutError):
                pass

        def send_sample(self, sample, *, scheduled=False):
            if isinstance(sample, dict) and "budget" in sample and (not scheduled or sample["stale"]):
                return self.send_json(sample, 503, sample["error"])
            self.send_json(sample)

        def send_file(self, file):
            with file:
                size = file.seek(0, 2)
                file.seek(0)
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    copyfileobj(file, self.wfile)
                except (ConnectionError, TimeoutError):
                    pass

        def do_GET(self):
            try:
                self.check_host_origin()
            except APIError as error:
                self.send_json({"error": str(error)}, error.status)
                return
            if serve_static(self, page, page_token_for(self.client_address[0], token)):
                return
            self.dispatch(self.read)

        def do_POST(self):
            self.dispatch(self.write)

        def body(self, limit=65536):
            lengths = self.headers.get_all("Content-Length", [])
            if (self.headers.get_content_type() != "application/json"
                    or self.headers.get("Transfer-Encoding") or len(lengths) != 1
                    or not re.fullmatch(r"[1-9][0-9]{0,5}", lengths[0])
                    or int(lengths[0]) > limit):
                raise APIError(400, f"Expected a JSON object of at most {limit} bytes")
            try:
                body = json.loads(self.rfile.read(int(lengths[0])), parse_constant=invalid_constant,
                                  parse_float=finite_float, object_pairs_hook=unique_fields)
                json.dumps(body, ensure_ascii=False).encode("utf-8")
            except (ValueError, UnicodeError, RecursionError, TimeoutError):
                raise APIError(400, "Invalid JSON body") from None
            if not isinstance(body, dict):
                raise APIError(400, "Expected a JSON object")
            return body

        def write(self, route, repo, params):
            if roadmap_only:
                raise APIError(403, "Only settings can change in Roadmap-only mode")
            raw_number = params.get("number")
            if route in CHECK_WRITES:
                if repo is not None or raw_number is not None:
                    raise APIError(400, "Unexpected repo or number parameter")
                kind, action = route.split("/")
                body = self.body()
                if action == "check":
                    if body:
                        raise APIError(400, "Expected an empty force-check body")
                    return self.send_json(tracking.write_check(kind), 202)
                return self.send_json(tracking.write_check(kind, check_result(kind, body)))
            if route == "runner":
                if not repo or params:
                    raise APIError(400, "Expected repo")
                return self.send_json(write_runner(tracking, repo, self.body(BODY_LIMIT)))
            if route not in {"cards", "leases", "test-slots", "custody", "ci-skips"}:
                raise APIError(404, "Unknown route")
            if not repo:
                raise APIError(400, "Expected repo")
            tracking.project(repo)
            if route == "ci-skips":
                self.authorize_operator()
                return self.send_json(write_ci_skip(tracking, repo, issue_number(raw_number), self.body()))
            if route == "custody" and raw_number is None:
                self.authorize_operator()
                number = None
            else:
                number = issue_number(raw_number)
            body = self.body()
            if route == "leases":
                return self.send_json(write_lease(tracking, repo, number, body))
            if route == "test-slots":
                return self.send_json(write_test_slot(tracking, repo, number, body))
            if route == "custody":
                return self.send_json(write_custody(tracking, repo, number, body))
            field, value = body.get("field"), body.get("value")
            if (not {"field", "value"} <= body.keys() or not isinstance(field, str) or field not in CARD_FIELDS
                    or value is not None and (not isinstance(value, str) or not 0 < len(value) <= 1024)):
                raise APIError(400, "Expected a card field and a text value or null")
            field, value, question, owner, release = card_arguments(body)
            caller = "loop" if self.headers.get("X-Fleet-Caller") == "loop" else "card"
            reason = "retry" if self.headers.get("X-Fleet-Retry") == "1" else "card_write"
            token = CARD_ORIGIN.set((caller, reason))
            try:
                self.send_json(write_field(tracking, repo, number, field, value, question=question, owner=owner,
                                           release=release))
            finally:
                CARD_ORIGIN.reset(token)

        def stream(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                for frame in tracking.events.stream(observer.stop):
                    self.wfile.write(frame)
            except (ConnectionError, TimeoutError):
                pass

        def dispatch(self, handler):
            try:
                self.authorize()
                route, repo, params = parse_target(self.path)
                if self.command == "GET" and route in {"status", "events"} and repo is None and not params:
                    return handler(route, repo, params)
                numbered = self.command == "GET" and route == "issues" and "number" in params
                self.issue_deadline = issue_deadline() if numbered else None
                wait = min(queue_seconds, max(0, self.issue_deadline.left())) if numbered else queue_seconds
                if not slots.acquire(timeout=wait):
                    if numbered:
                        raise IssueReadTimeout("issue read timed out waiting for a handler")
                    raise APIError(503, "Tracking is busy")
                try:
                    if route == "execution":
                        return execution_settings(self, tracking, repo, params, bool(operator_digest), roadmap_only)
                    if route == "worker-settings":
                        return worker_settings(self, tracking.projects, repo, params, bool(operator_digest))
                    handler(route, repo, params)
                finally:
                    slots.release()
            except APIError as error:
                self.send_json({"error": str(error)}, error.status)
            except (StoreError, AccountsStoreError):
                self.send_json({"error": "Tracking store unavailable"}, 503)
            except IssueReadTimeout as error:
                self.send_json({"error": str(error)}, 504, str(error))
            except BudgetReached as error:
                self.send_json(error.fields(), 503, str(error))
            except CardRateLimited as error:
                self.send_json({"error": str(error)}, 429, str(error))
            except (OSError, HTTPException, PollUnavailable, CardWriteError):
                self.send_json({"error": "Tracking source unavailable"}, 503)

        def read(self, route, repo, params):
            raw_number = params.get("number")
            if route in {"health", "roadmap-health"}:
                return self.send_json(health(tracking, roadmap_only, fleet=route == "health"))
            if route == "events" and (repo is not None or params):
                if not repo:
                    raise APIError(400, "Expected repo")
                since = params.get("since")
                if since is not None and not re.fullmatch(r"0|[1-9][0-9]{0,17}", since):
                    raise APIError(400, "Since must be a nonnegative integer")
                limit = issue_number(params["limit"], "Limit") if "limit" in params else None
                return self.send_json(tracking.event_page(repo, since and int(since), limit))
            if route == "events":
                return self.stream()
            if route == "runner":
                if not repo:
                    raise APIError(400, "Expected repo")
                return self.send_json(read_runner(tracking, repo, params))
            if route == "artifact" and repo:
                tracking.project(repo)
                try:
                    file = tracking.poller.artifact(repo, issue_number(raw_number, "Artifact ID"),
                                                    Deadline(ARTIFACT_BUDGET_SECONDS))
                except ValueError as error:
                    raise APIError(413, str(error)) from error
                except (DeadlineReached, TimeoutError) as error:
                    raise APIError(504, f"artifact download stopped: {error or 'timed out'}") from error
                if file is None:
                    raise APIError(404, "Unknown artifact")
                return self.send_file(file)
            if route == "ci-errors" and repo:
                tracking.project(repo)
                return self.send_json(ci_errors(tracking.poller, repo, commit_sha(params.get("sha")),
                                                cursor(params.get("cursor"))))
            if route == "runs" and repo and "sha" in params:
                tracking.project(repo)
                sha = commit_sha(params["sha"])
                if len(sha) != 40:
                    raise APIError(400, "Expected a full commit SHA")
                return self.send_sample(tracking.poller.commit_runs(repo, sha, Deadline(10),
                                                                    refresh=params.get("fresh") == "1"))
            if route == "workflow" and repo:
                tracking.project(repo)
                if not WORKFLOW_FILE.fullmatch(params.get("name", "")):
                    raise APIError(400, "Expected a workflow file name")
                return self.send_sample(tracking.poller.dispatch_workflow(repo, params["name"], Deadline(15)))
            if route == "artifacts" and repo:
                tracking.project(repo)
                return self.send_sample(tracking.poller.artifacts(repo, issue_number(raw_number, "Run ID"),
                                                                artifact_name(params.get("name")),
                                                                Deadline(ARTIFACTS_BUDGET_SECONDS)))
            if route not in PROJECT_READS | GLOBAL_READS:
                raise APIError(404, "Unknown route")
            if route in PROJECT_READS and not repo:
                raise APIError(400, "Expected repo")
            if route == "issue-lookup":
                if len(params) != 1:
                    raise APIError(400, "Expected one issue number, title or prefix")
                field, value = next(iter(params.items()))
                if field == "number":
                    value = issue_number(value)
                elif not value.strip() or any(ord(char) < 32 for char in value):
                    raise APIError(400, "Expected a nonempty issue title or prefix")
                return self.send_json(tracking.lookup_issue(repo, field, value))
            if (route in GLOBAL_READS and repo is not None
                    or raw_number is not None and route not in {"issues", "leases", *JOB_READS}):
                raise APIError(400, "Unexpected repo or number parameter")
            fresh = "fresh" in params
            if fresh and (route != "issues" or params["fresh"] != "1" or raw_number is None):
                raise APIError(400, "Expected fresh=1 with an issue number")
            if route == "issues" and "comments" in params:
                if params["comments"] != "1" or raw_number is None:
                    raise APIError(400, "Expected comments=1 with an issue number")
                tracking.project(repo)
                number = issue_number(raw_number)
                return self.send_json(tracking.poller.issue_flights.read(
                    (repo, number, "comments"), lambda: tracking.poller.comments(repo, number),
                    fresh=True, deadline=self.issue_deadline))
            if route == "issues" and raw_number is not None:
                caller = "issues"
                if fresh:
                    caller = "loop" if self.headers.get("X-Fleet-Caller") == "loop" else "fresh"
                return self.send_json(tracking.issue(repo, issue_number(raw_number), fresh=fresh, caller=caller,
                                                     deadline=self.issue_deadline))
            if route == "custody":
                return self.send_json(read_custody(tracking, repo))
            if route == "outcomes":
                return self.send_json(read_outcomes(tracking, repo, params.get("since")))
            label = JOB_READS.get(route)
            number = issue_number(raw_number, label or "Issue number") if raw_number is not None or label else None
            result = tracking.read(route, repo, number)
            if route in JOB_READS or route in {"issues", "runs", "milestones", "pulls", "heads"}:
                return self.send_sample(result, scheduled=route not in JOB_READS)
            self.send_json(result)

    return Server(address, Handler)


def invalid_constant(value):
    raise ValueError(value)


def finite_float(value):
    number = float(value)
    if not isfinite(number):
        raise ValueError(value)
    return number


def unique_fields(pairs):
    if len(body := dict(pairs)) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return body
