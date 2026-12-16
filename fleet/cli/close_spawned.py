"""Close only the terminal handles recorded on this session's coder lease."""

import os
import sys

from fleet.loop.run.ownership import guarded_close
from fleet.cli.lease import _issue_number
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import load_machine, orca_target
from fleet.config.project import ConfigError
from fleet.orca import Orca, OrcaError


def add_parser(verbs):
    parser = verbs.add_parser("close-spawned", help="close terminals recorded on the ticket's coder lease")
    parser.add_argument("number", type=_issue_number)
    parser.add_argument("--all", action="store_true", help="include live spawned sessions")
    session_arguments(parser, ("repo",))
    parser.set_defaults(run_close_spawned=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        print("fleet close-spawned: FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session", file=sys.stderr)
        return 1
    try:
        leases = api("leases", repo=args.repo, number=args.number)
        close_spawned(Orca(timeout=60), leases, owner, include_live=args.all)
    except (TrackingError, ConfigError, OrcaError) as error:
        print(f"fleet close-spawned: {error}", file=sys.stderr)
        return 1
    return 0


def close_spawned(orca, leases, owner, *, include_live, allow_missing=False):
    coder = next((row for row in leases if row["role"] == "coder"), None)
    if coder is None and allow_missing:
        return
    if coder is None or any(coder["session"][key] != value for key, value in owner.items()):
        raise TrackingError("this session does not hold the ticket's coder lease")
    host = coder["session"]["host"]
    orcas = {host: orca}
    errors = []
    for entry in coder.get("spawned", ()):
        target, terminal = entry["host"], entry["terminal"]
        if not (include_live or entry["done"]) or (target, terminal) == (host, owner["terminal"]):
            continue
        try:
            if target not in orcas:
                orcas[target] = Orca(timeout=60, **orca_target(load_machine(), target))
            guarded_close(orcas[target], terminal, dispatch=entry.get("dispatch"), host=target)
        except (OrcaError, ConfigError) as error:
            errors.append(str(error))
    if errors:
        raise OrcaError("\n".join(errors))
