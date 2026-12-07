"""Requeue a ticket and close the sessions recorded on its leases, resuming an unfinished release on retry."""

import json
import re
from argparse import ArgumentTypeError
from dataclasses import asdict
from urllib.parse import urlencode
from urllib.request import Request
from uuid import uuid4

from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common, find_ticket
from fleet.cli.track import _text, call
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
    parser.add_argument("--request", type=_request, help="caller's ID for this release; repeat it to retry safely")
    add_common(parser, lambda args, c: release_ticket(c, args.issue, args.reason, args.request))


def release_ticket(c, number, reason, request=None):
    repo = c.project.repository
    _, info = find_ticket(c, number)
    with advisor_lock(repo, number):
        with open_project(c.project.database) as store:
            receipt = store.release_receipt(request) if request else None
            if receipt is not None and receipt["issue"] != number:
                raise Refused(f"release request {request} belongs to #{receipt['issue']}")
            if receipt is not None and receipt["finished"]:
                return _result(receipt)
            operation = store.release_operation(number)
            if operation is not None and request and operation["id"] != request:
                raise Refused(f"#{number} has an unfinished release {operation['id']}; rerun with --request {operation['id']}")
            if operation is None:
                leases = sorted((lease for lease in store.list_leases() if lease.issue == number),
                                key=lambda lease: ROLE_ORDER.index(lease.role))
                targets = [{"role": lease.role, "session": asdict(lease.session)} for lease in leases]
                operation = store.begin_release(number, request or uuid4().hex, reason.strip(), targets, info.agent)
                if not leases:
                    store.release_step_done(operation["id"], "comment")
                    operation["done"].append("comment")
        Release(c, number, operation).run()
    return _result(operation)


def _request(value):
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value):
        raise ArgumentTypeError("expected 1 to 128 letters, digits, dots, colons, underscores or hyphens")
    return value


def _result(operation):
    return {"issue": operation["issue"], "released": sorted(target["role"] for target in operation["targets"]),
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
            if write_card(self.c.tracking, self.repo, self.number, field, values[field], self.operation["id"]):
                break
            self._done(field)
        with open_project(self.c.project.database) as store:
            store.finish_release(self.operation["id"])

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

    def _done(self, step):
        with open_project(self.c.project.database) as store:
            store.release_step_done(self.operation["id"], step)
        self.operation["done"].append(step)


def write_card(tracking, repo, number, field, value, operation):
    query = urlencode({"repo": repo, "number": number})
    body = json.dumps({"field": field, "value": value, "release": operation}).encode()
    request = Request(f"{tracking.url}/api/cards?{query}", data=body, method="POST",
                      headers={"Content-Type": "application/json"}
                      | ({"Authorization": f"Bearer {tracking.token}"} if tracking.token else {}))
    return bool(call("cards", request, json.load).get("claimed"))
