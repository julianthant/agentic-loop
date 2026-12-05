"""fleet audit start: start one audit lead that spreads the audit workers over the codebase."""

from fleet.cli.plan import start_role, today
from fleet.cli.start import add_common


def add_parser(verbs):
    parser = verbs.add_parser("audit", help="start a codebase audit")
    start = parser.add_subparsers(dest="action", required=True).add_parser("start", help="start the audit lead")
    add_common(start, lambda args, c: audit(c))


def audit(c):
    repo = c.project.repository
    workers = ", ".join(c.machine["roles"]["audit_workers"])
    brief = "\n".join((
        f"/goal Audit the {repo} codebase and deliver one ranked findings report.",
        "Role: audit lead. Read-only: you and your workers edit nothing.",
        f"Split the codebase into areas and start audit workers on these routes: {workers}. "
        "Spread the areas so no worker or account carries more than its share.",
        "Each worker reports dead code, stale flags and high-risk bugs as file:line facts. "
        "Merge their findings into one report ranked by risk and send it in your final report.",
    ))
    # One audit a day: a repeat on the same day finds the running lead.
    return start_role(c, "audit_lead", key=f":audit:{today()}", title="audit lead", brief=brief)
