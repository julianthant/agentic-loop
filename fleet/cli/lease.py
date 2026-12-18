import json
import os
import sys
from argparse import REMAINDER, ArgumentTypeError, Namespace
from pathlib import Path

from fleet import journal
from fleet.orca.lease_hook import bounded_duration, lifecycle_event, run_bounded
from fleet.orca.worker_environment import local_store, write_environment
from fleet.store import LeaseNotFound, StoreError, open_project, seats, validate_lease_event
from fleet.store.accounts import AccountsStoreError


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
    update.add_argument("--note", type=_note, help="append one dated line to the ticket's journal in progress.md")
    hook = actions.add_parser("hook", help="handle one agent lifecycle event from standard input")
    hook.set_defaults(run_lease=run_hook, role=role)
    bind = actions.add_parser("bind", help="register a supervised worker's launch receipt on this host")
    bind.add_argument("terminal")
    bind.add_argument("values")
    bind.set_defaults(run_lease=bind_environment, role=role)
    unbind = actions.add_parser("unbind", help="withdraw a matching worker environment on this host")
    unbind.add_argument("terminal")
    unbind.add_argument("dispatch")
    unbind.set_defaults(run_lease=bind_environment, role=role)
    show = actions.add_parser("show", help="print a supervised worker's lease environment on this host")
    show.add_argument("terminal")
    show.add_argument("--probe", nargs=2, metavar=("REQUEST", "DISPATCH"))
    show.set_defaults(run_lease=show_environment, role=role)
    bounded = verbs.add_parser("bounded", help="run a command with an explicit worker deadline")
    bounded.add_argument("seconds", type=bounded_duration)
    bounded.add_argument("command", nargs=REMAINDER)
    bounded.set_defaults(run_lease=bounded_command)


def update(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if getattr(args, "note", None):
        if (progress := journal.session_progress(args.issue, args.role)) is None:
            print("fleet lease update: only a coder session with FLEET_PROJECT keeps the ticket journal", file=sys.stderr)
            return 1
        try:
            journal.append(progress, args.note)
        except OSError as error:
            print(f"fleet lease update: the journal in progress.md could not be written: {error}", file=sys.stderr)
            return 1
    if args.db is None:
        return update_remote(args, owner)
    try:
        with open_project(args.db) as store:
            store.update_lease(args.issue, args.role, **owner, event=args.event)
    except LeaseNotFound as error:
        if getattr(args, "hook", False):
            return 0
        print(error, file=sys.stderr)
        return 1
    except StoreError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def run_hook(_args):
    if not all(os.environ.get(key) for key in ("FLEET_REPO", "FLEET_ISSUE", "FLEET_ROLE", "FLEET_DISPATCH_ID",
                                               "ORCA_TERMINAL_HANDLE")):
        return 0
    try:
        event = lifecycle_event(json.load(sys.stdin))
        if event is None:
            return 0
        issue, role = _issue_number(os.environ["FLEET_ISSUE"]), _role(os.environ["FLEET_ROLE"])
        event = validate_lease_event(event)
    except (ArgumentTypeError, ValueError) as error:
        print(f"fleet lease hook: {error}", file=sys.stderr)
        return 1
    return update(Namespace(issue=issue, role=role, db=os.environ.get("FLEET_DB") or None, event=event, hook=True))


def bind_environment(args):
    if os.environ.get("ORCA_AGENT_LAUNCH_TOKEN"):
        print(f"fleet lease {args.action}: a launch controller must {args.action} the worker's environment", file=sys.stderr)
        return 1
    try:
        accounts = local_store()
        accounts.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.action == "unbind":
            accounts.reservations(seats.withdraw_environment, args.terminal, args.dispatch)
        else:
            write_environment(accounts, args.terminal, json.loads(args.values))
    except (AccountsStoreError, OSError, ValueError) as error:
        print(f"fleet lease {args.action}: {error}", file=sys.stderr)
        return 1
    return 0


def require_claim(terminal, values, *, probe=None):
    from fleet.cli.track import TrackingError, api

    owner = {"dispatch": values["FLEET_DISPATCH_ID"], "terminal": terminal}
    issue, role = int(values["FLEET_ISSUE"]), values["FLEET_ROLE"]
    try:
        if probe:
            key, dispatch = probe
            if (dispatch != owner["dispatch"] or values["FLEET_DB"] or not os.environ.get("FLEET_API_TOKEN")
                    or not values.get("FLEET_API_URL")):
                raise AccountsStoreError("No authenticated matching launch binding")
            result = api("leases", {"action": "publication", "role": role, "request": key, **owner},
                         repo=values["FLEET_REPO"], number=issue, endpoint=values["FLEET_API_URL"])
            if result != {"published": True}:
                raise AccountsStoreError("No matching launch reservation")
        elif database := values["FLEET_DB"]:
            if not Path(database).is_file():
                raise AccountsStoreError("No lease database for this session")
            with open_project(database) as store:
                store.require_environment(issue, role, **owner)
        else:
            result = api("leases", {"action": "environment", "role": role, **owner},
                         repo=values["FLEET_REPO"], number=issue, endpoint=values.get("FLEET_API_URL"))
            if not isinstance(result, dict) or result.get("owned") is not True:
                raise AccountsStoreError("No confirmed lease or custody for this session")
    except (TrackingError, StoreError) as error:
        raise AccountsStoreError(str(error)) from error


def show_environment(args):
    try:
        store = local_store()
        record = store.read_worker_environment(args.terminal) if store.path.is_file() else None
        if record is not None:
            require_claim(args.terminal, record["values"], probe=args.probe)
    except (AccountsStoreError, OSError) as error:
        print(f"fleet lease show: {error}", file=sys.stderr)
        return 1
    if record is not None:
        print(json.dumps({"values": {"FLEET_DISPATCH_ID": args.probe[1]}} if args.probe else record))
    return 0


def bounded_command(args):
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        print("fleet bounded: expected <seconds> -- <command>", file=sys.stderr)
        return 2
    try:
        code = run_bounded(command, args.seconds)
    except (OSError, RuntimeError) as error:
        print(f"fleet bounded: {error}", file=sys.stderr)
        return 1
    return code if code >= 0 else 128 - code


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
        if getattr(args, "hook", False) and error.status == 404:
            return 0
        print(f"fleet lease update: {error}", file=sys.stderr)
        return 1
    return 0


def _note(value):
    if not value.strip() or len(value) > 1024:
        raise ArgumentTypeError("expected 1 to 1024 characters of text")
    return value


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
