import json
import os
import sys
from argparse import Namespace
from time import sleep
from uuid import uuid4

from fleet.cli.lease import _issue_number, update
from fleet.orca import Orca, OrcaError
from fleet.store import StoreError, open_project

WAIT = ("Keep this session open: end your turn and do not exit. Orca brings the answer into this session, and the "
        "loop neither prompts nor restarts it while the question is open. Then run fleet track to set your "
        "card's stage and step back to the work you resume.")
WAKE_POLL = 0.1


def add_parser(verbs):
    parser = verbs.add_parser("ask", help="ask the orchestrator; Orca wakes this session with the answer")
    parser.add_argument("question", nargs="+")
    parser.add_argument("--from", dest="sender", default=os.environ.get("ORCA_TERMINAL_HANDLE"),
                        help="asking terminal (default: this session's)")
    parser.add_argument("--issue", type=_issue_number, default=os.environ.get("FLEET_ISSUE") or None,
                        help="ticket the question is about (default: FLEET_ISSUE)")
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
    if db and dispatch and not _open(db, pending, dispatch):
        return 1
    try:
        receipt = Orca(timeout=10).ask(args.sender, question, os.environ.get("FLEET_RUN"))
    except (OrcaError, TimeoutError) as error:
        if db and dispatch and isinstance(error, OrcaError) and error.receipt.get("error") and not error.request:
            _registered(db, lambda store: store.drop_question(pending))
        print(f"fleet ask: {error}", file=sys.stderr)
        return 1
    if db and dispatch:
        sent = receipt.get("messageId")
        _registered(db, lambda store: store.rename_question(pending, sent) if sent else store.drop_question(pending))
    if args.issue and role and dispatch:
        update(Namespace(db=db, issue=args.issue, role=role, event=None))
    print(json.dumps({**receipt, "next": WAIT}))
    return 0


def _open(db, question, dispatch):
    while True:
        try:
            with open_project(db) as store:
                if store.open_question(question, dispatch) is not None:
                    return True
        except StoreError as error:
            print(f"fleet ask: {error}", file=sys.stderr)
            return False
        sleep(WAKE_POLL)


def _registered(db, change):
    try:
        with open_project(db) as store:
            change(store)
    except StoreError as error:
        print(f"fleet ask: {error}", file=sys.stderr)
        return False
    return True
