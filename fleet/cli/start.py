"""fleet start: the loop's start by hand, on the ticket's tier or on one named route; and the controls' shared setup."""

import json
import os
import secrets
import sys
from argparse import ArgumentTypeError
from dataclasses import dataclass, replace
from pathlib import Path
from time import time

from fleet.accounts.pick import account_route, pick_seat
from fleet.accounts.usage import check_accounts, configured_usage
from fleet.cli.loop import projects_at
from fleet.config.machine import check_route, config_dir, load_machine, orca_target
from fleet.config.project import ConfigError
from fleet.loop.decide import TICKET_TYPES, Action
from fleet.loop.run import actions
from fleet.loop.run.actions import Project, Seat
from fleet.loop.run.binding import coordinator, require_run
from fleet.loop.run.inputs import TrackingClient, read_ticket, unknown_tier
from fleet.loop.run.seating import reserved_claim, seatable, unreserved_off_host_claim
from fleet.orca import Orca
from fleet.store import open_project
from fleet.store.accounts import AccountsStore

WAITING = 75  # EX_TEMPFAIL: no free seat on the route; run the command again later
RELAY_TIMEOUT = 600  # a start makes a worktree and launches an agent, each inside the adapter's own timeout


class Refused(RuntimeError):
    pass


class Waiting(RuntimeError):
    pass


@dataclass(frozen=True)
class Controls:
    machine: dict
    project: Project
    host: str
    tracking: TrackingClient
    accounts: AccountsStore

    def orca(self, host=None):
        host = host or self.host
        # Orca refuses a start from a terminal that is not the Run's coordinator, so name the loop's.
        return Orca(**orca_target(self.machine, host), coordinator=coordinator(self.accounts))


def add_parser(verbs):
    parser = verbs.add_parser("start", help="start a ticket's coder by hand")
    parser.add_argument("issue", type=int)
    parser.add_argument("--route", type=route_arg, help="seat only this agent/model/effort route, or wait")
    parser.add_argument("--host", help="seat only this project host (default: the first free route on any)")
    add_common(parser, lambda args, c: start(c, args.issue, args.route, args.host))


def add_common(parser, action):
    parser.add_argument("--project", type=Path, default=Path(os.environ.get("FLEET_PROJECT") or "."),
                        metavar="PROJECT_ROOT", help="project checkout (default: FLEET_PROJECT, else here)")
    parser.add_argument("--tracking", default=os.environ.get("FLEET_API_URL", "http://127.0.0.1:8790"))
    parser.set_defaults(run_control=lambda args: guarded(args, action))


def route_arg(value):
    try:
        check_route("--route", "route", value)
    except ConfigError as error:
        raise ArgumentTypeError(str(error)) from None
    return value


def relay(args):
    """Rerun this command in a plain terminal: Orca lets no agent's terminal act as the loop's, which a start must."""
    # The plain terminal has neither this directory nor this environment, so the checkout and tracking travel as arguments.
    # A verb names in relay_session what the plain terminal cannot see: FLEET_ variables, and files relative to here.
    session = [part for name, flag in getattr(args, "relay_session", ()) if getattr(args, name) is not None
               for part in (flag, str(Path(getattr(args, name)).resolve() if name == "file" else getattr(args, name)))]
    command = [sys.executable, str(Path(sys.argv[0]).resolve()), *sys.argv[1:], *session,
               "--project", str(args.project.resolve()), "--tracking", args.tracking]
    code, output = Orca(environment="local").terminal_output(["sh", "-c", 'exec "$@" 2>&1', "fleet", *command], RELAY_TIMEOUT)
    print(output, end="", file=sys.stdout if code == 0 else sys.stderr)
    return code


def guarded(args, action):
    if os.environ.get("ORCA_AGENT_LAUNCH_TOKEN"):  # Orca gives this to an agent's terminal only
        try:
            return relay(args)
        except (RuntimeError, OSError) as error:
            print(f"fleet {args.verb}: {error}", file=sys.stderr)
            return 1
    try:
        result = action(args, controls(args))
    except Waiting as waiting:
        print(f"fleet {args.verb}: waiting: {waiting}", file=sys.stderr)
        return WAITING
    except (RuntimeError, OSError, ValueError) as error:
        print(f"fleet {args.verb}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def controls(args):
    machine = load_machine()
    host = machine["accounts"].get("local_host", "local")
    [project] = projects_at([args.project], machine)
    if host not in project.hosts:
        raise Refused(f"this host {host!r} is not one of the project's hosts")
    directory = config_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Controls(machine, project, host, TrackingClient(args.tracking, os.environ.get("FLEET_API_TOKEN")),
                    AccountsStore(directory / "accounts.sqlite3"))


def find_ticket(c, number):
    for row in c.tracking.issues(c.project.repository):
        if row["number"] == number:
            ticket, info = read_ticket(row, c.machine["tiers"])
            if ticket.open:
                return ticket, info
    raise Refused(f"#{number} is not an open issue in {c.project.repository}")


def coder_lease(c, number):
    with open_project(c.project.database) as store:
        return next((lease for lease in store.list_leases() if (lease.issue, lease.role) == (number, "coder")), None)


def pick(c, tier, kind, *, override=None, replacing=None, hosts=None):
    """Seat tier's first free route, or only override, on this host or on hosts; a lease being replaced does not hold its seat."""
    check_accounts(c.accounts, c.machine)  # the pick uses Orca's usage as of now
    now = time()
    with open_project(c.project.database) as store:
        # shortcut: counts this project's leases only; read every served project's when one host runs several.
        seats = [lease for lease in store.list_leases() if (lease.issue, lease.role) != replacing]
    free = [account for account in seatable(configured_usage(c.accounts, c.machine, now=now), c.machine)
            if account.key.host in (hosts or (c.host,))]
    seat = pick_seat(tier, kind, "coder", c.machine["tiers"], free, seats, now=now, limits=c.machine["limits"],
                     override=override)
    if seat.route is None:
        raise Waiting("; ".join(seat.wait_reasons))
    return Seat(seat.account.host, seat.account.account, seat.route, tier)


def start(c, number, route=None, host=None):
    if host is not None and host not in c.project.hosts:
        raise Refused(f"{host!r} is not one of the project's hosts: {', '.join(c.project.hosts)}")
    ticket, info = find_ticket(c, number)
    if ticket.type not in TICKET_TYPES:
        raise Refused(f"#{number} {f'is a {ticket.type}' if ticket.type else 'has no issue type'}; "
                      "only a Task or Bug issue starts")
    if coder_lease(c, number):
        raise Refused(f"#{number} already has a coder; use fleet restart")
    if reason := unknown_tier(ticket.tier, c.machine["tiers"]):
        raise Waiting(reason)
    # A start needs its own claim token, as the loop's do: the card's claim and Orca's request key carry it.
    # A rerun after a crash reuses the claim on the card, so Orca replays the first worker.
    action = Action("start", number, "coder", 0, ticket.tier)
    seat = actions.claimed_seat(info.agent, configured_usage(c.accounts, c.machine), ticket.tier, c.machine["limits"])
    if seat is None and (claim := actions.read_claim(info.agent)) and reserved_claim(c.accounts, c.project, action, claim[0]):
        raise Refused(f"#{number}'s claimed start reserved an Orca request that may have started it. "
                      "Restore its seat configuration to replay it.")
    if seat is not None and seat.host not in c.project.hosts:
        raise Refused("this ticket's start is already claimed on a host the project no longer names")
    if seat is not None and unreserved_off_host_claim(c.accounts, c.machine, c.project, action, seat):
        raise Refused(f"#{number} is claimed on {seat.host}, off the loop host, where a goal-first agent cannot start; "
                      "the orchestrator clears the card's claim to start it again")
    override = seat is not None and (host not in (None, seat.host) or (
        route is not None and route != seat.route and
        account_route(route, c.machine["limits"].get(seat.account, {})) != seat.route))
    if override and reserved_claim(c.accounts, c.project, action, seat.claim):
        raise Refused(f"#{number}'s claimed start on {seat.host} reserved an Orca request that may have started it; "
                      "rerun fleet start without --host or --route to replay it")
    if seat is None or override:
        seat = replace(pick(c, ticket.tier, info.kind, override=route, hosts=(host,) if host else tuple(c.project.hosts)),
                       claim=secrets.token_hex(6))
    actions.start(c.tracking, c.orca(seat.host), c.accounts, c.project, info, seat, action,
                  run=require_run(c.accounts), machine=c.machine)
    lease = coder_lease(c, number)
    return {"issue": number, "route": lease.session.route, "account": lease.session.account, "dispatch": lease.session.dispatch,
            "terminal": lease.session.terminal}
