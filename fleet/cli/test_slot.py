"""Reserve a WSL test slot for the current coder."""

import os
import sys

from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import WSL_HOST


def add_parser(verbs):
    parser = verbs.add_parser("test-slot", help="manage the current coder's WSL test reservation")
    actions = parser.add_subparsers(dest="action", required=True)
    take = actions.add_parser("take", help="reserve a WSL test slot")
    take.add_argument("--host", choices=(WSL_HOST,), required=True)
    release = actions.add_parser("release", help="release the current coder's slot")
    for action in (take, release):
        session_arguments(action, ("repo", "issue"))
        action.set_defaults(run_test_slot=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if os.environ.get("FLEET_ROLE") != "coder" or not all(owner.values()):
        print("fleet test-slot: a coder session is required", file=sys.stderr)
        return 1
    try:
        result = api("test-slots", {"action": args.action, **owner}, repo=args.repo, number=args.issue)
    except TrackingError as error:
        print(f"fleet test-slot: {error}", file=sys.stderr)
        return 1
    if args.action == "release":
        return 0
    if not result["granted"]:
        holders = ", ".join(f"{row['repository']}#{row['issue']}" for row in result["holders"])
        reason = f"WSL slots held by {holders}" if holders else "WSL testing is disabled"
        print(f"waiting: {reason}. Run checks in CI.", file=sys.stderr)
        return 75
    print("WSL test slot granted")
    return 0
