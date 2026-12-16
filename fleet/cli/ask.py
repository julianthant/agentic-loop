import json
import os
import sys
from argparse import Namespace
from time import sleep
from uuid import uuid4

from fleet.cli import track
from fleet.cli.lease import _issue_number, update
from fleet.cli.track import TrackingError, api
from fleet.loop.issue import decision_issue
from fleet.loop.run.followups import findings_request
from fleet.orca import Orca, OrcaError
from fleet.store import StoreError, open_project

WAIT = ("Keep this session open: end your turn and do not exit. Orca brings the answer into this session, and the "
        "loop neither prompts nor restarts it while the question is open. Then run fleet track to set your "
        "card's stage and step back to the work you resume.")
FINDINGS_WAIT = ("Keep this session open and end your turn. Orca brings the answer into this session. An answer alone does "
                 "not authorize edits: read the issue again, and start a fix only if it carries a current "
                 "'Ruling: approved follow-up for' this ticket. Otherwise record the answer in progress.md and, if it "
                 "ends the investigation, run fleet done --blocked \"Investigation complete: <answer>\".")
FINDINGS_SENT = ("The findings were already sent since the latest ruling and nothing was sent again. If the question is "
                 "still open, end your turn and wait. Use fleet ask without --findings for a different question.")
WAKE_POLL = 0.1


def add_parser(verbs):
    parser = verbs.add_parser("ask", help="ask the orchestrator; Orca wakes this session with the answer")
    parser.add_argument("question", nargs="+")
    parser.add_argument("--from", dest="sender", default=os.environ.get("ORCA_TERMINAL_HANDLE"),
                        help="asking terminal (default: this session's)")
    parser.add_argument("--issue", type=_issue_number, default=os.environ.get("FLEET_ISSUE") or None,
                        help="ticket the question is about (default: FLEET_ISSUE)")
    parser.add_argument("--findings", action="store_true",
                        help="send an investigation's findings, at most once until the next ruling on the issue")
    parser.set_defaults(run_ask=run)


def run(args):
    if not args.sender:
        print("fleet ask: no session terminal; set ORCA_TERMINAL_HANDLE or pass --from", file=sys.stderr)
        return 1
    question = " ".join(args.question)
    if args.issue:
        question = f"#{args.issue}: {question}"
    db, dispatch, role = (os.environ.get(name) or None for name in ("FLEET_DB", "FLEET_DISPATCH_ID", "FLEET_ROLE"))
    pending = f"ask:{uuid4()}"
    try:
        request = _findings_request(args) if getattr(args, "findings", False) else None
        wait = _local(db, args, role, dispatch, pending) if db and dispatch else _remote(args, role, dispatch, pending)
    except TrackingError as error:
        print(f"fleet ask: {error}", file=sys.stderr)
        return 1
    if not wait.open():
        return 1
    try:
        receipt = Orca(timeout=10).ask(args.sender, question, os.environ.get("FLEET_RUN"),
                                      **({"request": request} if request else {}))
    except (OrcaError, TimeoutError) as error:
        if request and isinstance(error, OrcaError) and error.code == "request_mismatch":
            wait.close(None)
            print(json.dumps({"sent": False, "next": FINDINGS_SENT}))
            return 0
        if isinstance(error, OrcaError) and error.receipt.get("error") and not error.request:
            wait.close(None)
        print(f"fleet ask: {error}", file=sys.stderr)
        return 1
    wait.close(receipt.get("messageId"))
    update(Namespace(db=db, issue=args.issue, role=role, event=None))
    print(json.dumps({**receipt, "next": FINDINGS_WAIT if request else WAIT}))
    return 0


def _findings_request(args):
    repo = os.environ.get("FLEET_REPO")
    if not (args.issue and repo):
        raise TrackingError("--findings needs the ticket's FLEET_ISSUE and FLEET_REPO; nothing was sent")
    return findings_request(repo, args.issue, decision_issue(track, repo, args.issue).get("comments") or [])


class _Wait:
    def __init__(self, admit, finish):
        self.admit, self.finish = admit, finish

    def open(self):
        while True:
            try:
                admitted = self.admit()
            except (StoreError, TrackingError) as error:
                print(f"fleet ask: {error}", file=sys.stderr)
                return False
            if admitted is not None:
                if admitted is not True:
                    print("fleet ask: tracking did not register this question's wait; nothing was sent", file=sys.stderr)
                    return False
                return True
            sleep(WAKE_POLL)

    def close(self, sent):
        try:
            self.finish(sent)
        except (StoreError, TrackingError) as error:
            print(f"fleet ask: {error}", file=sys.stderr)


def _local(db, args, role, dispatch, pending):
    terminal = os.environ.get("ORCA_TERMINAL_HANDLE")
    if not args.issue or not role or not terminal or args.sender != terminal:
        raise TrackingError("a managed local ask needs the current lease and terminal")

    def admit():
        with open_project(db) as store:
            return store.open_owned_question(pending, args.issue, role, dispatch=dispatch, terminal=terminal)

    def finish(sent):
        with open_project(db) as store:
            store.finish_owned_question(pending, args.issue, role, dispatch, terminal, sent)

    return _Wait(admit, finish)


def _remote(args, role, dispatch, pending):
    repo, terminal = os.environ.get("FLEET_REPO"), args.sender
    if not (args.issue and role and dispatch):
        raise TrackingError("fleet ask requires a current ticket lease; nothing was sent")
    if not (repo and os.environ.get("FLEET_API_URL")):
        raise TrackingError("a managed remote ask needs FLEET_REPO and FLEET_API_URL to register its wait; "
                            "nothing was sent")
    if terminal != os.environ.get("ORCA_TERMINAL_HANDLE"):
        raise TrackingError("a managed remote ask is sent from its own session's terminal; nothing was sent")
    where = {"repo": repo, "number": args.issue}
    owner = {"role": role, "dispatch": dispatch, "terminal": terminal, "question": pending}

    def admit():
        return api("leases", {"action": "ask", **owner}, **where)["open"]

    def finish(sent):
        api("leases", {"action": "asked", **owner, "sent": sent}, **where)

    return _Wait(admit, finish)
