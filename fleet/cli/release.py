"""Requeue a ticket and close the sessions recorded on its leases."""

from fleet.cli.lease import _issue_number
from fleet.cli.start import add_common, find_ticket
from fleet.cli.track import _text
from fleet.github.client import GitHub
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.release import release
from fleet.store import open_project

QUEUED_STATE = "Queued"


def add_parser(verbs):
    parser = verbs.add_parser("release", help="requeue a ticket and release its coder, reviewer and advisor sessions")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--reason", required=True, type=_text, help="reason to post on the issue")
    add_common(parser, lambda args, c: release_ticket(c, args.issue, args.reason))


def release_ticket(c, number, reason):
    repo = c.project.repository
    with advisor_lock(repo, number):
        with open_project(c.project.database) as store:
            leases = [lease for lease in store.list_leases() if lease.issue == number]
        if not leases:
            return {"issue": number, "released": []}
        find_ticket(c, number)
        GitHub().comment(repo, number, f"Fleet release: {reason.strip()}")
        released = [lease.role for lease in leases if release(c.orca(lease.session.host), c.project, lease)]
        for field, value in (("step", reason.strip()), ("stage", QUEUED_STATE), ("status", "Todo")):
            c.tracking.write_card(repo, number, field, value)
    return {"issue": number, "released": released}
