from fleet.cli.start import Refused, Waiting, add_common, coder_lease, find_ticket, pick
from fleet.loop.decide import Action
from fleet.loop.run import actions
from fleet.loop.run.binding import require_run
from fleet.loop.run.custody import recover_idle_replacement, restart_request_key
from fleet.loop.run.restart import restart as replace_coder, seat_refused
from fleet.store import open_project
from fleet.store.events import by_hand


def add_parser(verbs):
    parser = verbs.add_parser("restart", help="replace a ticket's coder with a fresh session")
    parser.add_argument("issue", type=int)
    add_common(parser, lambda args, c: restart(c, args.issue))


def restart(c, number, *, override=None):
    _, info = find_ticket(c, number)
    lease = coder_lease(c, number)
    if lease is None:
        raise Refused(f"#{number} has no coder; use fleet start")
    tier = lease.session.tier
    action = Action("restart", number, "coder", lease.restarts + 1, tier)
    old_orca = c.orca(lease.session.host)
    recover_idle_replacement(old_orca, c.accounts, c.project.database, lease)
    request = restart_request_key(c.accounts, c.project, action, lease)
    with open_project(c.project.database) as store:
        override = override or store.reroute_route(lease.session.dispatch)
    try:
        seat = actions.saved_seat(c.accounts, request) or pick(c, tier, info.kind, override=override,
                                                               replacing=(number, "coder"))
    except Waiting as error:
        seat_refused(c.accounts, lease, error)
        raise
    session = replace_coder(c.orca(seat.host), old_orca, c.accounts, c.project, info, seat, action, lease,
                            tracking=c.tracking, run=require_run(c.accounts), machine=c.machine,
                            log=by_hand("restarted"))
    c.tracking.write_card(c.project.repository, number, "agent", session.route)
    lease = coder_lease(c, number)
    return {"issue": number, "route": session.route, "account": session.account, "dispatch": lease.session.dispatch,
            "terminal": lease.session.terminal, "restarts": lease.restarts}
