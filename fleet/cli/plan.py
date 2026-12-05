"""fleet plan start: start a planner on the planner model; start_role starts any session that holds no lease."""

from dataclasses import asdict
from time import gmtime, strftime

from fleet.cli.start import add_common, pick
from fleet.loop.run.actions import launch_worker
from fleet.loop.run.binding import require_run


def add_parser(verbs):
    parser = verbs.add_parser("plan", help="start a planner")
    start = parser.add_subparsers(dest="action", required=True).add_parser("start", help="start a planner on an issue")
    start.add_argument("--issue", type=int, required=True)
    add_common(start, lambda args, c: plan(c, args.issue))


def plan(c, number):
    repo = c.project.repository
    brief = "\n".join((
        f"/goal Plan {repo}#{number} with the operator and publish its tickets.",
        "Role: load the dev-plan skill.",
        f"You are the planner for {repo}#{number}. Read the issue and its comments, settle the plan with the "
        "operator, and publish each ticket with fleet ticket. Write no code.",
    ))
    return start_role(c, "planner", key=f"#{number}:planner", title=f"#{number} planner", brief=brief)


def start_role(c, role, *, key, title, brief):
    """Start one session on role's model in the project's checkout; a repeated key finds the first one."""
    route = c.machine["roles"][role]
    # shortcut: these sessions hold no lease, so later seat picks do not count them; add a lease role if seats run short.
    seat = pick(c, role, "backend", override=route)
    started = launch_worker(
        c.orca(), c.accounts, c.machine, seat, run=require_run(c.accounts), worktree=c.project.hosts[c.host],
        brief=brief, title=title, request=f"fleet:{c.project.repository}{key}",
    )
    receipt = asdict(started)
    return {"role": role, **{key: receipt[key] for key in ("route", "account", "dispatch", "terminal")}}


def today():
    return strftime("%Y-%m-%d", gmtime())
