"""fleet track: set this session's lease stage and its card's stage and step through tracking."""

import json
import os
import sys
from argparse import ArgumentTypeError
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fleet import journal
from fleet.cli.lease import _issue_number, _role
from fleet.loop.decide import HOLD_STATE

TIMEOUT = 10


class TrackingError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def add_parser(verbs):
    parser = verbs.add_parser("track", help="set this session's card stage and step and its lease stage")
    parser.add_argument("--state", type=_text, required=True, help="the card's Agent state, also written as the lease stage")
    parser.add_argument("--step", type=_text, required=True, help="one sentence for the card's Step field")
    session_arguments(parser)
    parser.set_defaults(run_track=run)


SESSION = {"repo": str, "issue": _issue_number, "role": _role}


def session_arguments(parser, names=tuple(SESSION)):
    """Add the named --repo, --issue and --role, defaulting to FLEET_REPO, FLEET_ISSUE and FLEET_ROLE."""
    for name in names:
        default = os.environ.get(f"FLEET_{name.upper()}") or None
        parser.add_argument(f"--{name}", type=SESSION[name], default=default, required=default is None)


def _text(value):
    if not value.strip() or len(value) > 1024:
        raise ArgumentTypeError("expected 1 to 1024 characters of text")
    return value


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        print("fleet track: FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session", file=sys.stderr)
        return 1
    if args.role == "advisor":
        print("fleet track: an advisor is read-only and writes nothing to the ticket's card or stage", file=sys.stderr)
        return 1
    if args.state.casefold() == HOLD_STATE.casefold():
        print(f"fleet track: {HOLD_STATE} is a hold. To request a decision, keep your current stage and use fleet ask.",
              file=sys.stderr)
        return 1
    where = {"repo": args.repo, "number": args.issue}
    try:
        if progress := journal.session_progress(args.issue, args.role):
            journal.append(progress, f"{args.state}: {args.step}")
    except OSError as error:
        print(f"fleet track: the journal in progress.md could not be written: {error}", file=sys.stderr)
        return 1
    try:
        api("leases", {"action": "stage", "role": args.role, "stage": args.state, **owner}, **where)
        session = {"role": args.role, **owner}
        api("cards", {"field": "stage", "value": args.state, "owner": session}, **where)
        api("cards", {"field": "step", "value": args.step, "owner": session}, **where)
    except TrackingError as error:
        print(f"fleet track: {error}", file=sys.stderr)
        return 1
    return 0


def tracking_request(route, body=None, *, endpoint=None, **query):
    url = (endpoint or os.environ.get("FLEET_API_URL", "http://127.0.0.1:8790")).rstrip("/") + f"/api/{route}"
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if token := os.environ.get("FLEET_API_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    return Request(url + (f"?{urlencode(query)}" if query else ""), headers=headers,
                   data=None if body is None else json.dumps(body).encode())


def api(route, body=None, *, timeout=TIMEOUT, **query):
    """GET (no body) or POST one tracking API route and return its JSON reply."""
    return call(route, tracking_request(route, body, **query), json.load, timeout)


def fresh_issue(repo, number):
    sample = api("issues", repo=repo, number=number, fresh="1")
    if not isinstance(sample, dict) or sample.get("stale") or not isinstance(sample.get("data"), dict):
        raise TrackingError("tracking has no fresh issue data")
    return sample["data"]


def call(route, request, read, timeout=TIMEOUT):
    try:
        with urlopen(request, timeout=timeout) as response:
            return read(response)
    except HTTPError as error:
        try:
            message = json.load(error).get("error")
        except (ValueError, AttributeError, OSError):
            message = None
        raise TrackingError(f"{route}: HTTP {error.code}: {message or error.reason}", error.code) from error
    except (URLError, OSError, ValueError) as error:
        raise TrackingError(f"tracking API unavailable: {error}") from error
