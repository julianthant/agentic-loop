"""fleet reroute: record a ticket's new tier or route, then restart its coder on it."""

from dataclasses import replace

from fleet.cli.restart import restart
from fleet.cli.start import Refused, add_common, coder_lease, route_arg
from fleet.loop.run.binding import require_run
from fleet.store import open_project
from fleet.store.events import by_hand


def add_parser(verbs):
    parser = verbs.add_parser("reroute", help="move a ticket's coder to another tier or route")
    parser.add_argument("issue", type=int)
    to = parser.add_mutually_exclusive_group(required=True)
    to.add_argument("--tier")
    to.add_argument("--route", type=route_arg)
    add_common(parser, lambda args, c: reroute(c, args.issue, tier=args.tier, route=args.route))


def reroute(c, number, *, tier=None, route=None):
    if tier is not None and tier not in c.machine["tiers"]:
        raise Refused(f"no tier {tier!r}; the tiers are {', '.join(c.machine['tiers'])}")
    tiers = c.machine["tiers"]
    others = {r for name, routes in tiers.items() if name != "top" for r in routes}
    if tier == "top" or (route is not None and route in tiers.get("top", ()) and route not in others):
        raise Refused("the top tier only advises; coders can ask for advice with fleet escalate")
    lease = coder_lease(c, number)
    if lease is None:
        raise Refused(f"#{number} has no coder; use fleet start --route")
    require_run(c.accounts)
    old = lease.session
    new_route = route or old.route
    account = old.account if new_route.partition("/")[0] == old.route.partition("/")[0] else ""
    session = replace(old, tier=tier or old.tier, route=new_route, account=account)
    with open_project(c.project.database) as store:
        store.replace_session(number, "coder", session, previously=old, log=by_hand("rerouted", f"to {route or session.tier}"))
    if route is not None:
        c.tracking.write_card(c.project.repository, number, "agent", route)
    return restart(c, number, override=route)
