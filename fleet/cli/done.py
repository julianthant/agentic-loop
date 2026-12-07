"""End a coder round and transfer its pushed head or blocker to the loop."""

import json
import os
import re
import sys
from argparse import ArgumentTypeError
from pathlib import Path

from fleet.cli.track import TrackingError, _text, api, session_arguments
from fleet.github.checkout import git
from fleet.github.tickets import task_branch_problem
from fleet.orca import Orca, OrcaError
from fleet.orca.harness import _recent_lines
from fleet.store import valid_model_id
from fleet.store.authors import COMMIT


def add_parser(verbs):
    parser = verbs.add_parser("done", help="end a coder round and hand CI or a blocker to the loop")
    choices = parser.add_mutually_exclusive_group(required=True)
    choices.add_argument("--pushed", type=full_sha)
    choices.add_argument("--blocked", type=_text)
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
        if code or task_branch_problem(branch):
            return fail("run from the ticket's task branch")
        if args.pushed:
            project = os.environ.get("FLEET_PROJECT")
            if not project:
                return fail("the coder session has no project path")
            progress = Path(project) / "roadmap" / "tickets" / str(args.issue) / "progress.md"
            if not re.search(rf"\b{args.pushed}\b", progress.read_text(encoding="utf-8")):
                return fail(f"progress.md must name pushed commit {args.pushed}")
            capture_context(args.repo, args.issue, owner)
        outcome = {"pushed": args.pushed} if args.pushed else {"blocked": args.blocked}
        api("leases", {"action": "done", "role": "coder", "branch": branch,
                       "worktree": str(worktree), **owner, **outcome}, repo=args.repo, number=args.issue, timeout=75)
        print(f"fleet done: handed #{args.issue} to the loop", flush=True)
        if args.pushed:
            print("Your terminal is parked. End your turn and leave it open for the next round.", flush=True)
        else:
            Orca(timeout=10).close_terminal(owner["terminal"])
    except (OSError, UnicodeError, TrackingError, OrcaError) as error:
        return fail(str(error))
    return 0


def capture_context(repo, issue, owner):
    """Use the provider session already observed on this lease, even on a remote coder host."""
    try:
        leases = api("leases", repo=repo, number=issue)
        lease = next((row for row in leases if row["role"] == "coder"
                      and all(row["session"][key] == value for key, value in owner.items())), None)
        if lease is None:
            return
        session = (lease["harness"] or {}).get("model_session_id")
        if not valid_model_id(session):
            return
        agent = lease["session"]["route"].split("/", 1)[0]
        try:
            tokens = transcript_context(agent, session)
        except OSError:
            tokens = None
        event = {"kind": "context", "session_id": session, "context_tokens": tokens}
        api("leases", {"action": "update", "role": "coder", "event": event, **owner}, repo=repo, number=issue)
    except TrackingError:
        pass


def transcript_context(agent, session):
    if agent == "codex":
        root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
        pattern = f"rollout-*-{session}.jsonl"
    elif agent == "claude":
        root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        pattern = f"{session}.jsonl"
    else:
        return None
    paths = list(root.expanduser().rglob(pattern))
    if len(paths) != 1:
        return None
    with paths[0].open("rb") as stream:
        for line in _recent_lines(stream):
            if (tokens := context_record(agent, line)) is not None:
                return tokens
    return None


def context_record(agent, line):
    if (b'"token_count"' if agent == "codex" else b'"usage"') not in line:
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    if agent == "codex":
        payload = record.get("payload")
        if record.get("type") != "event_msg" or not isinstance(payload, dict) or payload.get("type") != "token_count":
            return None
        info = payload.get("info")
        usage = info.get("last_token_usage") if isinstance(info, dict) else None
        keys = ("input_tokens",)
    else:
        message = record.get("message")
        if record.get("type") != "assistant" or record.get("isSidechain") or not isinstance(message, dict):
            return None
        usage = message.get("usage")
        keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    if isinstance(usage, dict) and "input_tokens" in usage:
        values = [usage.get(key, 0) for key in keys]
        if all(type(value) is int and 0 <= value < 2**31 for value in values):
            return sum(values)
    return None


def current_worktree():
    code, root = git(Path.cwd(), "rev-parse", "--show-toplevel")
    if code:
        raise OSError("run from the ticket worktree")
    return Path(root)


def fail(message):
    print(f"fleet done: {message}", file=sys.stderr)
    return 1
