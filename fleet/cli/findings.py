from argparse import ArgumentTypeError
from time import time

from fleet.cli.plan import start_role, today
from fleet.cli.start import add_common
from fleet.store import open_project
from fleet.store.findings import check_counts, fix_blockers, listing

DAY = 24 * 60 * 60
TEXT_WIDTH = 240


def add_parser(verbs):
    parser = verbs.add_parser("findings", help="list review blockers by Checkable tag, or start the session that groups them")
    actions = parser.add_subparsers(dest="action", required=True)
    listed = actions.add_parser("list", help="print each FIX blocker and the count per check")
    listed.add_argument("--since", type=days, default=7, metavar="DAYS", help="how many days back to read (default: 7)")
    listed.add_argument("--full", action="store_true", help=f"print whole blockers, not their first {TEXT_WIDTH} characters")
    add_common(listed, lambda args, c: found(c, args.since, args.full))
    add_common(actions.add_parser("start", help="start the findings session"), lambda args, c: session(c))


def days(value):
    try:
        count = int(value)
    except ValueError:
        count = 0
    if count < 1:
        raise ArgumentTypeError("expected a whole number of days, 1 or more")
    return count


def found(c, since, full):
    with open_project(c.project.database) as store:
        blockers = fix_blockers(store, c.project.repository, time() - since * DAY)
    return {"days": since, "verdicts": len({(blocker.issue, blocker.sha) for blocker in blockers}),
            "counts": check_counts(blockers), "blockers": listing(blockers, None if full else TEXT_WIDTH)}


def session(c):
    repo = c.project.repository
    brief = "\n".join((
        f"Group the review blockers recorded for {repo} into classes and report the check that would prevent each.",
        "Role: findings. Read-only: edit no code and no issue, and publish no ticket.",
        "Load the correct skill for two of its steps only: grouping mistakes into classes, where a class counts once "
        "it has happened twice, and choosing the highest level that would prevent each class. Leave its fix and "
        "prove steps to the tickets you propose.",
        f"Run `fleet findings list --since 7 --full` in this checkout to read the blockers of {repo}. In your final "
        "report give each class with its issue numbers, the level you chose, the check that would have caught it "
        "and where that check would live.",
    ))
    return start_role(c, "orchestrator", key=f":findings:{today()}", title="findings", brief=brief)
