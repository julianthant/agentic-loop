"""Requeue a ticket and close the sessions recorded on its leases, resuming an unfinished release on retry."""

from dataclasses import asdict
from uuid import uuid4

from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common, find_ticket
from fleet.cli.track import _text
from fleet.github.client import GitHub
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.release import release
from fleet.store import LeaseSession, open_project

QUEUED_STATE = "Queued"
ROLE_ORDER = ("advisor", "reviewer", "coder")
CARD_STEPS = ("step", "stage", "status")


def add_parser(verbs):
    parser = verbs.add_parser("release", help="requeue a ticket and release its coder, reviewer and advisor sessions")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--reason", required=True, type=_text, help="reason to post on the issue")
    add_common(parser, lambda args, c: release_ticket(c, args.issue, args.reason))


def release_ticket(c, number, reason):
    repo = c.project.repository
    with advisor_lock(repo, number):
        with open_project(c.project.database) as store:
            operation = store.release_operation(number)
            if operation is None:
                leases = sorted((lease for lease in store.list_leases() if lease.issue == number),
                                key=lambda lease: ROLE_ORDER.index(lease.role))
                if not leases:
                    return {"issue": number, "released": []}
                targets = [{"role": lease.role, "session": asdict(lease.session)} for lease in leases]
                operation = store.begin_release(number, uuid4().hex, reason.strip(), targets)
        find_ticket(c, number)
        Release(c, number, operation).run()
    return {"issue": number, "released": sorted(target["role"] for target in operation["targets"]),
            "operation": operation["id"]}


class Release:
    def __init__(self, c, number, operation):
        self.c, self.number, self.operation = c, number, operation
        self.repo = c.project.repository
        self.marker = f"<!-- fleet-release {operation['id']} -->"

    def run(self):
        if "comment" not in self.operation["done"]:
            if not self._commented():
                GitHub().comment(self.repo, self.number, f"Fleet release: {self.operation['reason']}\n\n{self.marker}")
            self._done("comment")
        for target in self.operation["targets"]:
            if target["role"] not in self.operation["done"]:
                self._close(target)
        values = {"step": self.operation["reason"], "stage": QUEUED_STATE, "status": "Todo"}
        for field in CARD_STEPS:
            if field in self.operation["done"]:
                continue
            if self._claimed():
                break
            self.c.tracking.write_card(self.repo, self.number, field, values[field])
            self._done(field)
        with open_project(self.c.project.database) as store:
            store.finish_release(self.number, self.operation["id"])

    def _commented(self):
        comments = self.c.tracking.issue(self.repo, self.number).get("comments") or []
        return any(self.marker in (comment.get("body") or "") for comment in comments)

    def _close(self, target):
        lease = self._current(target)
        if lease is not None and not release(self.c.orca(lease.session.host), self.c.project, lease) \
                and self._current(target) is not None:
            raise Refused(f"#{self.number}: the {target['role']} session is still open; run fleet release again")
        self._done(target["role"])

    def _current(self, target):
        session = LeaseSession(**target["session"])
        with open_project(self.c.project.database) as store:
            return next((lease for lease in store.list_leases()
                         if (lease.issue, lease.role, lease.session) == (self.number, target["role"], session)), None)

    def _claimed(self):
        originals = {(target["role"], LeaseSession(**target["session"])) for target in self.operation["targets"]}
        with open_project(self.c.project.database) as store:
            leases = [lease for lease in store.list_leases() if lease.issue == self.number]
        if any((lease.role, lease.session) not in originals for lease in leases):
            return True
        _, info = find_ticket(self.c, self.number)
        return (info.agent or "").startswith("claim ")

    def _done(self, step):
        with open_project(self.c.project.database) as store:
            store.release_step_done(self.number, self.operation["id"], step)
        self.operation["done"].append(step)
