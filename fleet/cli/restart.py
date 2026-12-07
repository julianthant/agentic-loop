"""fleet restart: stop a ticket's coder and start a fresh one that continues from its progress file."""

from fleet.cli.start import Refused, add_common, coder_lease, find_ticket, pick
from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.binding import require_run
from fleet.loop.run.custody import restart_request_key
from fleet.store import open_project


def add_parser(verbs):
    parser = verbs.add_parser("restart", help="replace a ticket's coder with a fresh session")
    parser.add_argument("issue", type=int)
    add_common(parser, lambda args, c: restart(c, args.issue))


def restart(c, number, *, override=None):
    """Start the new coder on the lease's tier, or only on override, then stop the old one."""
    _, info = find_ticket(c, number)
    lease = coder_lease(c, number)
    if lease is None:
        raise Refused(f"#{number} has no coder; use fleet start")
    tier = lease.session.tier
    action = Action("restart", number, "coder", lease.restarts + 1, tier)
    request = restart_request_key(c.accounts, c.project, action, lease)
    with open_project(c.project.database) as store:
        override = override or store.reroute_route(lease.session.dispatch)
    seat = actions.saved_seat(c.accounts, request) or pick(c, tier, info.kind, override=override,
                                                           replacing=(number, "coder"))
    session = actions.restart(c.orca(), c.orca(lease.session.host), c.accounts, c.project, info, seat, action, lease,
                    run=require_run(c.accounts), machine=c.machine)
    c.tracking.write_card(c.project.repository, number, "agent", session.route)
    lease = coder_lease(c, number)
    return {"issue": number, "route": session.route, "account": session.account, "dispatch": lease.session.dispatch,
            "terminal": lease.session.terminal, "restarts": lease.restarts}
