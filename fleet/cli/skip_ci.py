import json
import os
import sys
from pathlib import Path

from fleet.cli.lease import _issue_number
from fleet.cli.track import TrackingError, _text, call, tracking_request
from fleet.config.project import ConfigError, load_project

TIMEOUT = 60
WORKER_ROLES = {"coder", "reviewer", "advisor"}


def add_parser(verbs):
    parser = verbs.add_parser(
        "skip-ci", help="operator: clear a ticket's current head for review without waiting for task CI")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--reason", required=True, type=_text, help="why task CI is skipped, posted on the issue")
    parser.add_argument("--project", type=Path, default=Path(os.environ.get("FLEET_PROJECT") or "."),
                        metavar="PROJECT_ROOT", help="project checkout (default: FLEET_PROJECT, else here)")
    parser.set_defaults(run_skip_ci=run)


def run(args):
    try:
        if os.environ.get("FLEET_ROLE") in WORKER_ROLES:
            raise ValueError("this control is for the operator, not a worker or reviewer lease")
        token = os.environ.get("FLEET_OPERATOR_TOKEN", "")
        if not token.isascii() or not token.isprintable() or not token.strip() or token != token.strip():
            raise ValueError("Set FLEET_OPERATOR_TOKEN in the operator shell")
        repo = load_project(args.project)["repository"]
        request = tracking_request("ci-skips", {"reason": args.reason.strip()}, repo=repo, number=args.issue)
        request.add_unredirected_header("X-Fleet-Operator-Token", token)
        result = call("ci-skips", request, json.load, TIMEOUT)
    except (TrackingError, ConfigError, OSError, ValueError) as error:
        print(f"fleet skip-ci: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0
