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
from fleet.cli.loop import projects_at
from fleet.config.machine import check_route, config_dir, load_machine
from fleet.config.project import ConfigError
from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.actions import Project, Seat
from fleet.loop.run.binding import require_run
from fleet.loop.run.inputs import TrackingClient, read_ticket
from fleet.orca import Orca
from fleet.store import open_project
from fleet.store.accounts import AccountsStore

WAITING = 75  # EX_TEMPFAIL: no free seat on the route; run the command again later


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
        return Orca(environment="local" if host == self.host else host)


def add_parser(verbs):
    parser = verbs.add_parser("start", help="start a ticket's coder by hand")
    parser.add_argument("issue", type=int)
    parser.add_argument("--route", type=route_arg, help="seat only this agent/model/effort route, or wait")
    add_common(parser, lambda args, c: start(c, args.issue, args.route))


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


def guarded(args, action):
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
    [project] = projects_at([args.project], host)
    if host not in project.hosts:
        raise Refused(f"this host {host!r} is not one of the project's hosts")
    directory = config_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Controls(machine, project, host, TrackingClient(args.tracking, os.environ.get("FLEET_API_TOKEN")),
                    AccountsStore(directory / "accounts.sqlite3"))


def find_ticket(c, number):
    for row in c.tracking.issues(c.project.repository):
        if row["number"] == number:
            ticket, info = read_ticket(row)
            if ticket.open:
                return ticket, info
    raise Refused(f"#{number} is not an open issue in {c.project.repository}")


def coder_lease(c, number):
    with open_project(c.project.database) as store:
        return next((lease for lease in store.list_leases() if (lease.issue, lease.role) == (number, "coder")), None)


def pick(c, tier, kind, *, override=None, replacing=None):
    """Seat tier's first free route, or only override; a lease being replaced does not hold its seat."""
    now = time()
    with open_project(c.project.database) as store:
        # shortcut: counts this project's leases only; read every served project's when one host runs several.
        seats = [lease for lease in store.list_leases() if (lease.issue, lease.role) != replacing]
    free = [account for account in c.accounts.list_accounts(now=now) if account.key.host == c.host]
    seat = pick_seat(tier, kind, "coder", c.machine["tiers"], free, seats, now=now, limits=c.machine["limits"],
                     override=override)
    if seat.route is None:
        raise Waiting("; ".join(seat.wait_reasons))
    return Seat(c.host, seat.account.account, seat.route, tier)


def start(c, number, route=None):
    ticket, info = find_ticket(c, number)
    if coder_lease(c, number):
        raise Refused(f"#{number} already has a coder; use fleet restart")
    # A start needs its own claim token, as the loop's do: the card's claim and Orca's request key carry it.
    # A rerun after a crash reuses the claim on the card, so Orca replays the first worker.
    seat = actions.claimed_seat(info.agent, c.accounts.list_accounts(), ticket.tier)
    if seat is not None and seat.host != c.host:
        raise Refused("this ticket's start is already claimed on another host")
    if seat is None or (route is not None and route != seat.route and
                        account_route(route, c.machine["limits"].get(seat.account, {})) != seat.route):
        seat = replace(pick(c, ticket.tier, info.kind, override=route), claim=secrets.token_hex(6))
    actions.start(c.tracking, c.orca(), c.accounts, c.project, info, seat, Action("start", number, "coder", 0, ticket.tier),
                  run=require_run(c.accounts), machine=c.machine)
    lease = coder_lease(c, number)
    return {"issue": number, "route": lease.session.route, "account": lease.session.account, "dispatch": lease.session.dispatch,
            "terminal": lease.session.terminal}
