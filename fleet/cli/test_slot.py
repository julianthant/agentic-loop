"""Keep legacy WSL slot commands callable for one release."""

import sys
from argparse import SUPPRESS

from fleet.config.machine import WSL_HOST


def add_parser(verbs):
    parser = verbs.add_parser("test-slot", help="retired WSL test reservation command")
    actions = parser.add_subparsers(dest="action", required=True)
    take = actions.add_parser("take", help="direct callers to task CI")
    take.add_argument("--host", choices=(WSL_HOST,), help=SUPPRESS)
    release = actions.add_parser("release", help="accept a legacy release request")
    for action in (take, release):
        action.add_argument("--repo", help=SUPPRESS)
        action.add_argument("--issue", type=int, help=SUPPRESS)
        action.set_defaults(run_test_slot=run)


def run(args):
    if args.action == "release":
        return 0
    print("WSL runs only the full-suite runner; run checks in CI", file=sys.stderr)
    return 75
