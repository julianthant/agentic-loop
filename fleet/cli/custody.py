"""fleet custody: take and release a project's named resource for the current coder."""

import os
import sys

from fleet.cli.track import TrackingError, api, session_arguments


def add_parser(verbs):
    parser = verbs.add_parser("custody", help="take or release a named resource from fleet.toml")
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in (("take", "take the resource or queue for it"), ("release", "free the resource")):
        action = actions.add_parser(name, help=text)
        action.add_argument("resource")
        session_arguments(action, ("repo", "issue"))
        action.set_defaults(run_custody=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if os.environ.get("FLEET_ROLE") != "coder" or not all(owner.values()):
        print("fleet custody: a coder session is required", file=sys.stderr)
        return 1
    try:
        result = api("custody", {"action": args.action, "resource": args.resource, **owner},
                     repo=args.repo, number=args.issue)
    except TrackingError as error:
        print(f"fleet custody: {error}", file=sys.stderr)
        return 1
    if args.action == "release":
        print(f"{args.resource} released")
        return 0
    if result["granted"]:
        print(f"{args.resource} granted. Run fleet custody release {args.resource} when done.")
        return 0
    print(f"waiting: {args.resource} held by {args.repo}#{result['holder']}; you are number {result['position']} "
          "in the queue. End your turn and wait: the loop mails you when you hold it.", file=sys.stderr)
    return 75
