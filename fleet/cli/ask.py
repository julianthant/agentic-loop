"""fleet ask: send a question to the orchestrator, where it is listed for a decision."""

import json
import os
import sys

from fleet.cli.lease import _issue_number
from fleet.orca import Orca, OrcaError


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
        # A launched session is outside the Run, so it names the loop's Run, whose mail goes to the orchestrator.
        run = os.environ.get("FLEET_RUN")
        receipt = Orca(timeout=10).call("orchestration", "ask", "--from", args.sender, "--question", question,
                                        *(("--to", f"run:{run}") if run else ()))
    except OrcaError as error:
        print(f"fleet ask: {error}", file=sys.stderr)
        return 1
    print(json.dumps(receipt))
    return 0
