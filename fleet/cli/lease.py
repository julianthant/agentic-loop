import json
import os
import sys
from argparse import ArgumentTypeError
from pathlib import Path

from fleet.store import StoreError, open_project, validate_lease_event


def add_parser(verbs):
    lease = verbs.add_parser("lease", help="manage a project lease")
    actions = lease.add_subparsers(dest="action", required=True)
    update = actions.add_parser("update", help="refresh the current session's lease")
    db = os.environ.get("FLEET_DB") or None
    issue = os.environ.get("FLEET_ISSUE") or None
    role = os.environ.get("FLEET_ROLE") or None
    update.add_argument("--db", type=Path, default=db)
    update.add_argument("--issue", type=_issue_number, default=issue, required=issue is None)
    update.add_argument("--role", type=_role, default=role, required=role is None)
    update.add_argument("--event", type=_event, help="record a worker lifecycle hook event")


def update(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if args.db is None:
        return update_remote(args, owner)
    try:
        with open_project(args.db) as store:
            store.update_lease(args.issue, args.role, **owner, event=args.event)
    except StoreError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def update_remote(args, owner):
    from fleet.cli.track import TrackingError, api

    repo = os.environ.get("FLEET_REPO")
    if not (repo and os.environ.get("FLEET_API_URL") and os.environ.get("FLEET_API_TOKEN") and all(owner.values())):
        print("fleet lease update: set --db or configure the tracking API and remote session environment", file=sys.stderr)
        return 1
    try:
        event = {"event": args.event} if args.event is not None else {}
        api("leases", {"action": "update", "role": args.role, **owner, **event}, repo=repo, number=args.issue)
    except TrackingError as error:
        print(f"fleet lease update: {error}", file=sys.stderr)
        return 1
    return 0


def _event(value):
    try:
        return validate_lease_event(json.loads(value))
    except ValueError as error:
        raise ArgumentTypeError(str(error)) from None


def _issue_number(value):
    try:
        number = int(value)
    except ValueError:
        raise ArgumentTypeError("issue must be a positive integer") from None
    if not 0 < number < 2**63:
        raise ArgumentTypeError("issue must be a positive SQLite integer")
    return number


def _role(value):
    if value not in ("coder", "reviewer", "advisor"):
        raise ArgumentTypeError("role must be coder, reviewer or advisor")
    return value
