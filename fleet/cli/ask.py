"""fleet ask: send a question to the orchestrator, where it is listed for a decision."""

import json
import os
import sys
from argparse import Namespace

from fleet.cli.lease import _issue_number, update
from fleet.orca import Orca, OrcaError

WAIT = ("Keep this session open: end your turn and do not exit. Orca brings the answer into this session, and the "
        "loop neither prompts nor restarts it while the question is open. Then run fleet track to set your "
        "card's stage and step back to the work you resume.")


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
    try:
        receipt = Orca(timeout=10).ask(args.sender, question, os.environ.get("FLEET_RUN"))
    except OrcaError as error:
        print(f"fleet ask: {error}", file=sys.stderr)
        return 1
    role = os.environ.get("FLEET_ROLE")
    if args.issue and role and os.environ.get("FLEET_DISPATCH_ID"):
        db = os.environ.get("FLEET_DB") or None
        update(Namespace(db=db, issue=args.issue, role=role, event=None))
    print(json.dumps({**receipt, "next": WAIT}))
    return 0
