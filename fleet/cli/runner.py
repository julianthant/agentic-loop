import os
import sys

from fleet.cli.track import TrackingError, api

LOG_TIMEOUT = 60


def add_parser(verbs):
    parser = verbs.add_parser("runner", help="read the full-suite runner's results")
    commands = parser.add_subparsers(dest="action", required=True)
    for name, action, text in (("log", show_log, "print a run's full log"),
                               ("errors", show_errors, "print a run's red files and first errors")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--sha", help="commit tested (default: the last recorded run)")
        command.add_argument("--repo", default=os.environ.get("FLEET_REPO"), help="owner/name (default: FLEET_REPO)")
        if name == "log":
            command.add_argument("--run", help="run ID, for one run of a commit tested more than once")
        command.set_defaults(run_runner=lambda args, action=action: run(args, action))


def run(args, action):
    if not args.repo:
        return fail("needs --repo or FLEET_REPO")
    try:
        chosen = {key: value for key in ("sha", "run") if (value := getattr(args, key, None))}
        return action(args, {"repo": args.repo} | chosen)
    except TrackingError as error:
        return fail(str(error))


def show_log(args, query):
    reply = api("runner", timeout=LOG_TIMEOUT, log=1, **query)
    if reply["log"] is None:
        return fail(f"no log: {heading(reply['run'])}")
    print(reply["log"], end="")
    return 0


def show_errors(args, query):
    runs = api("runner", **query)["runs"]
    if not runs:
        return fail("no full-suite run is recorded")
    print(heading(runs[0]))
    for row in runs[0]["red"]:
        print(f"\n{row['path']}\n  {row['error']}")
    return 0


def heading(record):
    reason = f": {record['reason']}" if record["reason"] else ""
    return f"full suite {record['sha'][:7]}: {record['outcome']}, {len(record['red'])} red{reason}"


def fail(message):
    print(f"fleet runner: {message}", file=sys.stderr)
    return 1
