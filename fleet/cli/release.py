import json
import re
from argparse import ArgumentTypeError
from dataclasses import asdict
from time import time
from urllib.parse import urlencode
from urllib.request import Request

from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common, find_ticket
from fleet.cli.track import _text, call
from fleet.github.client import GitHub
from fleet.loop.issue import decision_issue
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.board import status_for
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.ownership import cleanup_admission
from fleet.loop.run.release import release
from fleet.loop.run.review_custody import forget_attempt
from fleet.loop.run.terminal_proof import STALE_HANDLE, Verdict, worker_verdict
from fleet.orca.launch import launched
from fleet.store import LeaseSession, open_project, seats
from fleet.store.events import by_hand

QUEUED_STATE = "Queued"
ROLE_ORDER = ("advisor", "reviewer", "coder")
CARD_STEPS = ("step", "stage", "agent", "status")


def add_parser(verbs):
    parser = verbs.add_parser("release", help="requeue a ticket and release its coder, reviewer and advisor sessions")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--reason", required=True, type=_text, help="reason to post on the issue")
    parser.add_argument("--request", type=_request, required=True,
                        help="caller's ID for this release; repeat the same ID to retry or replay it safely")
    add_common(parser, _release_and_wake)


def _release_and_wake(args, c):
    result = release_ticket(c, args.issue, args.reason, args.request)
    c.accounts.request_check("loop", follow_up=True)
    return result


def release_ticket(c, number, reason, request):
    with advisor_lock(c.project.repository, number):
        operation = _operation(c, number, reason, request)
        if not operation["finished"]:
            Release(c, number, operation).run()
    return _result(operation)


def _stale_coder(number, request, targets, holds):
    stale = [row for row in holds if row[4] == STALE_HANDLE]
    if not stale:
        return None
    coder = next((t["session"] for t in targets if t["role"] == "coder"), None)
    row = stale[0]
    if (len(stale) != 1 or not coder or len(row) not in (8, 11) or json.loads(row[7])[2] != "coder"
            or (row[3], row[5], row[6]) != (coder["dispatch"], coder["host"], coder["terminal"])):
        raise Refused(f"#{number}: stale reservation has no unique matching coder. "
                      "Check the original launch host and let Fleet reconcile the hold before retrying "
                      f"fleet release with --request {request}")
    return row


def _operation(c, number, reason, request):
    with open_project(c.project.database) as store:
        receipt = store.release_receipt(request)
        unfinished = store.release_operation(number)
    if receipt is not None:
        if receipt["issue"] != number:
            raise Refused(f"release request {request} belongs to #{receipt['issue']}")
        return receipt
    if unfinished is not None:
        raise Refused(f"#{number} has an unfinished release {unfinished['id']}; rerun with --request {unfinished['id']}")
    _, info = find_ticket(c, number)
    with open_project(c.project.database) as store:
        leases = sorted((lease for lease in store.list_leases() if lease.issue == number),
                        key=lambda lease: ROLE_ORDER.index(lease.role))
        targets = [{"role": lease.role, "session": asdict(lease.session)} for lease in leases]
        uncertain = c.accounts.reservations(seats.release_targets, c.project.database, number)
        _stale_coder(number, request, targets, uncertain)
        operation = store.begin_release(number, request, reason.strip(), targets, info.agent, uncertain=uncertain)
        if operation is None or operation["id"] != request:
            raise Refused(f"#{number} has another unfinished release; rerun this command")
        if not leases:
            store.release_step_done(request, "comment")
            operation["done"].append("comment")
    return operation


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
        holds = self.operation["holds"].get("uncertain", [])
        stale = _stale_coder(self.number, self.operation["id"], self.operation["targets"], holds)
        if stale and "coder" in self.operation["done"] and not self.c.accounts.reservations(
                seats.verified_exit, stale[3], stale[5], stale[6]):
            self._retry("the saved coder step lacks an exact recorded exit")
        if "comment" not in self.operation["done"]:
            if not self._commented():
                GitHub().comment(self.repo, self.number, f"Fleet release: {self.operation['reason']}\n\n{self.marker}")
            self._done("comment")
        for target in self.operation["targets"]:
            if target["role"] not in self.operation["done"]:
                self._close(target, stale if target["role"] == "coder" else None)
        with open_project(self.c.project.database) as store:
            if "review_restored" in store.release_receipt(self.operation["id"])["done"]:
                store.finish_release(self.operation["id"])
                return
        values = {"step": self.operation["reason"], "stage": QUEUED_STATE, "agent": None}
        for field in CARD_STEPS:
            if field in self.operation["done"]:
                continue
            if field == "status":
                row = decision_issue(self.c.tracking, self.repo, self.number)
                ticket, _ = read_ticket(row)
                values[field], _ = status_for(ticket, values["step"])
            if write_card(self.c.tracking, self.repo, self.number, field, values[field], self.operation["id"]):
                break
            self._done(field)
        else:
            self.c.accounts.reservations(seats.clear_uncertain, [stale] if stale else holds, time())
        if not forget_attempt(self.c.accounts, self.c.project, self.number):
            raise Refused(f"#{self.number}: a reviewer start is still unproven; the loop settles it, "
                          "then run fleet release again")
        with open_project(self.c.project.database) as store:
            store.finish_release(self.operation["id"])

    def _commented(self):
        comments = decision_issue(self.c.tracking, self.repo, self.number).get("comments") or []
        return any(self.marker in (comment.get("body") or "") for comment in comments)

    def _retry(self, reason):
        raise Refused(f"#{self.number}: {reason}. Check the original coder on its launch host, "
                      f"then retry fleet release with --request {self.operation['id']}")

    def _recover(self, lease, saved):
        accounts, database = self.c.accounts, str(self.c.project.database.resolve())
        session = lease.session
        dispatch, host, terminal = session.dispatch, session.host, session.terminal

        def captured(connection, proof=None):
            rows = seats.release_targets(connection, database, self.number)
            worker = seats.unique_stop_evidence(connection, dispatch)
            if (not launched(dispatch) or not worker or worker["request"] != saved[0]
                    or not worker["replacement"]
                    or not any(row[:len(saved)] == tuple(saved) for row in rows)):
                self._retry("the reservation no longer identifies the captured coder")
            if proof is not None:
                if worker != proof:
                    self._retry("the captured reservation changed during exit verification")
                seats.record_exit(connection, dispatch, time(), host=host, terminal=terminal)
            return worker

        with replacement_lock(database, self.number, "coder"):
            with open_project(database) as store:
                request = store.replacement_request(dispatch)
            with cleanup_admission(accounts, self.c.machine["accounts"], database, request,
                                   dispatch, host, terminal, incumbent=lease) as allowed:
                if not allowed or request and request != saved[2]:
                    self._retry("the captured coder changed or has a competing claim")
                worker = accounts.reservations(captured)
                if worker["exited_at"] is None:
                    if len(saved) == 8:
                        self._retry("the original pane and worktree are missing from this receipt, "
                                    "so Fleet needs an exact recorded exit for the captured coder")
                    verdict = worker_verdict(self.c.orca(host), worker, strict=True)
                    if verdict is Verdict.LIVE:
                        self._retry("the captured terminal is live")
                    if verdict is not Verdict.GONE:
                        self._retry("exit unproven, need a complete host listing excluding the terminal and pane")
                accounts.reservations(captured, worker)
                with open_project(database) as store:
                    if not store.acknowledge_close(lease, by_hand("released")):
                        self._retry("the coder changed during exit verification")
                return True

    def _close(self, target, stale):
        holds = self.operation["holds"].get("uncertain", [])
        session = LeaseSession(**target["session"])
        lease = self._current(target)
        if stale and lease is None:
            with open_project(self.c.project.database) as store:
                if any(row.issue == self.number and row.role == "coder" for row in store.list_leases()):
                    self._retry("another coder replaced the captured session")
            if not self.c.accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal):
                self._retry("the captured lease disappeared without confirmed exit")
        if lease is not None:
            database = self.c.project.database
            if stale:
                released = self._recover(lease, stale)
            elif lease.role != "reviewer" and self.c.accounts.reservations(seats.captured_close, holds, database, lease):
                with open_project(database) as store:
                    released = store.acknowledge_close(lease, by_hand("released"))
            else:
                released = release(self.c.orca(lease.session.host), self.c.project, lease, log=by_hand("released"),
                                   accounts=self.c.machine["accounts"] if lease.role == "reviewer" else None,
                                   check_store=self.c.accounts if lease.role == "reviewer" else None)
            if not released and self._current(target) is not None:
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
