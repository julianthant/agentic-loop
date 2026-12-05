import os
import sys
from argparse import ArgumentTypeError
from pathlib import Path

from fleet.store import StoreError, open_project


def add_parser(verbs):
    lease = verbs.add_parser("lease", help="manage a project lease")
    actions = lease.add_subparsers(dest="action", required=True)
    update = actions.add_parser("update", help="refresh the current session's lease")
    db = os.environ.get("FLEET_DB") or None
    issue = os.environ.get("FLEET_ISSUE") or None
    role = os.environ.get("FLEET_ROLE") or None
    update.add_argument("--db", type=Path, default=db, required=db is None)
    update.add_argument("--issue", type=_issue_number, default=issue, required=issue is None)
    update.add_argument("--role", type=_role, default=role, required=role is None)


def update(args):
    try:
        with open_project(args.db) as store:
            store.update_lease(
                args.issue, args.role,
                dispatch=os.environ.get("FLEET_DISPATCH_ID"),
                terminal=os.environ.get("ORCA_TERMINAL_HANDLE"),
            )
    except StoreError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def _issue_number(value):
    try:
        number = int(value)
    except ValueError:
        raise ArgumentTypeError("issue must be a positive integer") from None
    if not 0 < number < 2**63:
        raise ArgumentTypeError("issue must be a positive SQLite integer")
    return number


def _role(value):
    if value not in ("coder", "reviewer"):
        raise ArgumentTypeError("role must be coder or reviewer")
    return value
