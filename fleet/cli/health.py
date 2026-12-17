import json
from argparse import ArgumentParser
from http.client import HTTPException

from fleet.cli.track import TrackingError, api

LEVELS = ("healthy", "degraded", "critical")


def options(parser, scope):
    parser.add_argument("--verbose", action="store_true", help="show all checks and project selections")
    parser.add_argument("--json", action="store_true", help="print the complete report as JSON")
    parser.set_defaults(run_control=run, scope=scope)


def add_parser(verbs):
    options(verbs.add_parser("health", help="inspect Fleet and Roadmap without making changes"), "fleet")


def roadmap(argv=None):
    parser = ArgumentParser(prog="roadmap")
    verbs = parser.add_subparsers(required=True)
    options(verbs.add_parser("health", help="inspect the dashboard and GitHub sync"), "roadmap")
    args = parser.parse_args(argv)
    return run(args)


def valid(body, scope):
    if not (isinstance(body, dict) and body.get("scope") == scope and type(body.get("roadmap_only")) is bool
            and isinstance(body.get("checks"), list) and body["checks"] and isinstance(body.get("projects"), list)):
        return False
    for row in body["checks"]:
        if not (isinstance(row, dict) and row.get("status") in LEVELS and isinstance(row.get("name"), str)
                and isinstance(row.get("detail"), str) and isinstance(row.get("recovery"), (str, type(None)))):
            return False
    if body.get("status") != max((row["status"] for row in body["checks"]), key=LEVELS.index):
        return False
    return all(isinstance(p, dict) and isinstance(p.get("repository"), str)
               and p.get("mode") in ("running", "paused", "stopped") and type(p.get("selected")) is int
               for p in body["projects"])


def unavailable(scope, reason):
    if "HTTP 401:" in reason or "HTTP 403:" in reason:
        detail, recovery = "Access denied", "Check the tracking URL and service credentials."
    elif "HTTP 404:" in reason:
        detail, recovery = "Health endpoint missing", "Update the Roadmap service and retry."
    else:
        detail = "Unreachable or invalid response"
        recovery = "Check FLEET_API_URL and the Roadmap service, then run roadmap health."
    row = {"name": "Roadmap", "status": "critical", "detail": detail, "recovery": recovery}
    return {"scope": scope, "status": "critical", "roadmap_only": None, "checks": [row], "projects": []}


def run(args):
    try:
        body = api("health" if args.scope == "fleet" else "roadmap-health", timeout=10)
        if not valid(body, args.scope):
            body = unavailable(args.scope, "")
    except (TrackingError, HTTPException) as error:
        body = unavailable(args.scope, str(error))
    if args.json:
        print(json.dumps(body, sort_keys=True))
    else:
        print(f"{args.scope.title()} health · {body['status'].upper()}")
        for row in body["checks"]:
            if args.verbose or row["status"] != "healthy" or row["name"] in (
                    "Roadmap", "GitHub", "Configuration", "Code", "Fleet loop", "Workers"):
                print(f"  {row['name']:<20} {row['detail']}")
                if row.get("recovery"):
                    print(f"    {row['status'].upper()} · {row['recovery']}")
        for project in body["projects"]:
            print(f"  {project['repository']:<20} {project['mode']} · {project['selected']} selected")
    return LEVELS.index(body["status"])
