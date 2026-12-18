"""End a coder round and transfer its pushed head or blocker to the loop."""

import os
import re
import sys
from argparse import ArgumentTypeError
from pathlib import Path

from fleet import journal
from fleet.cli import track
from fleet.cli.done_evidence import evidence_problem, mapping_problem
from fleet.cli.done_scope import net_change_problem, scope_problem
from fleet.cli.track import TrackingError, _text, api, session_arguments
from fleet.config.project import ConfigError
from fleet.github.checkout import git
from fleet.github.branches import worker_branch_problem
from fleet.loop.issue import decision_issue
from fleet.loop.run.inputs import TrackingError as TicketError
from fleet.orca import OrcaError
from fleet.store import ticket_capacity
from fleet.store.authors import COMMIT


def add_parser(verbs):
    parser = verbs.add_parser("done", help="end a coder round and hand CI or a blocker to the loop")
    choices = parser.add_mutually_exclusive_group(required=True)
    choices.add_argument("--pushed", type=full_sha)
    choices.add_argument("--prepare-metadata", action="store_true")
    choices.add_argument("--blocked", type=_text)
    choices.add_argument("--project-handoff", action="store_true", help="save this round for the next free project slot")
    session_arguments(parser)
    parser.set_defaults(run_done=run)


def full_sha(value):
    if not COMMIT.fullmatch(value):
        raise ArgumentTypeError("expected a full commit SHA")
    return value


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if args.role != "coder" or os.environ.get("FLEET_ROLE") != "coder" or not all(owner.values()):
        return fail("requires the current coder session")
    try:
        worktree = current_worktree()
        code, ref = git(worktree, "symbolic-ref", "--quiet", "HEAD")
        branch = ref.removeprefix("refs/heads/")
        if code or worker_branch_problem(branch):
            return fail("run from the ticket's task branch")
        if args.pushed or args.prepare_metadata or args.project_handoff:
            project = os.environ.get("FLEET_PROJECT")
            if not project:
                return fail("the coder session has no project path")
            ticket = Path(project) / "roadmap" / "tickets" / str(args.issue)
        if args.project_handoff:
            if not (ticket / "handoff-coder.md").read_text(encoding="utf-8").strip():
                return fail("write handoff-coder.md before releasing the project slot")
            args.blocked = ticket_capacity.WAITING
        elif args.blocked == ticket_capacity.WAITING:
            return fail("use --project-handoff for an operator-selected session")
        if args.pushed:
            progress = (ticket / "progress.md").read_text(encoding="utf-8")
            if not re.search(rf"\b{args.pushed}\b", progress):
                return fail(f"progress.md must name pushed commit {args.pushed}")
            if problem := net_change_problem(project, worktree, args.pushed):
                return fail(problem)
            issue = decision_issue(track, args.repo, args.issue)
            members = [issue]
            if plan := issue.get("assignment"):
                if plan["branch"] != branch or plan["issues"][0] != args.issue:
                    return fail("Run from the assigned ticket branch and leader session")
                members.extend(decision_issue(track, args.repo, number) for number in plan["issues"][1:])
                if any(row.get("assignment") != plan or row["state"] != "open" for row in members):
                    return fail("A ticket member is closed or no longer assigned to this session")
                issue = issue | {"ticket_members": members}
            problems = [scope_problem(project, ticket, worktree, args, issue),
                        *(evidence_problem(worktree, member, args.pushed) for member in members),
                        mapping_problem(worktree, issue, args.pushed, progress)]
            if any(problems):
                return fail("; ".join(problem for problem in problems if problem))
        outcome = {"pushed": args.pushed} if args.pushed else {"blocked": args.blocked}
        if args.prepare_metadata:
            outcome = {"prepare_metadata": (ticket / "pr-body.md").read_text(encoding="utf-8")}
        api("leases", {"action": "done", "role": "coder", "branch": branch,
                       "worktree": str(worktree), **owner, **outcome}, repo=args.repo, number=args.issue, timeout=75)
        if args.prepare_metadata:
            print(f"fleet done: confirmed metadata for #{args.issue}. Push one empty commit and hand back its SHA.")
            return 0
        if args.pushed:
            journal.record_handback(ticket / "progress.md", args.pushed)
        print(f"fleet done: handed #{args.issue} to the loop", flush=True)
        if args.pushed:
            print("Your terminal is parked. End your turn and leave it open for the next round.", flush=True)
    except (OSError, UnicodeError, ConfigError, TrackingError, TicketError, OrcaError) as error:
        return fail(str(error))
    return 0


def current_worktree():
    code, root = git(Path.cwd(), "rev-parse", "--show-toplevel")
    if code:
        raise OSError("run from the ticket worktree")
    return Path(root)


def fail(message):
    print(f"fleet done: {message}", file=sys.stderr)
    return 1
