"""fleet ticket-check start: start one session that checks every open ticket against the others and the code."""

from fleet.cli.plan import start_role, today
from fleet.cli.start import add_common


def add_parser(verbs):
    parser = verbs.add_parser("ticket-check", help="check open tickets for overlap and drift")
    start = parser.add_subparsers(dest="action", required=True).add_parser("start", help="start the ticket check")
    add_common(start, lambda args, c: ticket_check(c))


def ticket_check(c):
    repo = c.project.repository
    brief = "\n".join((
        f"/goal Check every open ticket in {repo} and report overlaps and tickets out of date.",
        "Role: ticket check. Read-only: edit no code and no issue.",
        f"Read every open issue in {repo} and the code each one names. Report tickets that overlap "
        "(shared owned paths or the same outcome) and tickets out of date with the code, each with its "
        "issue numbers and the file:line evidence, in your final report.",
    ))
    # One check a day: a repeat on the same day finds the running session.
    return start_role(c, "orchestrator", key=f":ticket-check:{today()}", title="ticket check", brief=brief)
