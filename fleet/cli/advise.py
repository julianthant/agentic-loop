"""fleet advise: the coder starts one read-only top-tier advisor for its ticket and keeps coding."""

import os
import sys
from dataclasses import asdict
from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE, pick_seat
from fleet.accounts.usage import check_accounts
from fleet.cli.review import SHA, lease, trusted, worktree
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError
from fleet.loop.run.actions import Seat, launch_worker, session_lines
from fleet.loop.run.binding import require_run
from fleet.loop.run.inputs import ticket_kind
from fleet.orca import Orca, OrcaError
from fleet.store.accounts import AccountsStore, AccountsStoreError


def add_parser(verbs):
    parser = verbs.add_parser("advise", help="start this ticket's top-tier advisor; the coder keeps its lease")
    parser.add_argument("commit", help="the full SHA of the coder's current head")
    parser.add_argument("--reason", required=True, help="one line: what the coder tried and why it is stuck")
    db = os.environ.get("FLEET_DB") or None
    parser.add_argument("--db", default=db, required=db is None,
                        help="project database the advisor's lease update names (default: FLEET_DB)")
    session_arguments(parser, ("repo", "issue"))
    parser.set_defaults(run_advise=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    try:
        return advise(args, owner)
    except (TrackingError, OrcaError, AccountsStoreError, ConfigError, OSError) as error:
        return fail(str(error))


def advise(args, owner):
    repo, number = args.repo, args.issue
    if not SHA.fullmatch(args.commit):
        return fail("commit must be a full 40-character SHA")
    commit = args.commit
    issue = api("issues", repo=repo, number=number)["data"]
    leases = {row["role"]: row for row in issue.get("leases") or []}
    coder = leases.get("coder")
    if not coder or {key: coder["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the coder lease for #{number}")
    old = leases.get("advisor")
    if old and old["age_seconds"] < LEASE_DEAD_AGE:
        return fail(f"a live advisor already holds #{number}")
    machine = load_machine()
    # The advice number counts the Diagnosis comments, so a second escalation at the same SHA is a new round.
    advice = 1 + sum(1 for c in trusted(issue.get("comments") or []) if c["body"].startswith("Diagnosis:"))
    projects = api("projects")
    top = "top"
    store = AccountsStore(config_dir() / "accounts.sqlite3")
    check_accounts(store, machine)  # the pick uses Orca's usage as of now
    now = time()
    seat = pick_seat(
        top, ticket_kind(issue.get("body")), "reviewer", machine["tiers"], store.list_accounts(now=now),
        [lease(row) for p in projects for row in api("leases", repo=p["repository"])], now=now,
        limits=machine["limits"], host=coder["session"]["host"], coder_route=coder["session"]["route"],
    )
    if seat.route is None and not seat.wait_reasons:
        return fail(f"#{number} is a UI ticket: it has no advisor")
    if seat.route is None:
        return fail("no free advisor route: " + "; ".join(seat.wait_reasons))
    seat = Seat(seat.account.host, seat.account.account, seat.route, top)
    attempt = old["restarts"] + 1 if old else 0
    started = launch_worker(
        Orca(environment="local", timeout=60), store, machine, seat, run=require_run(store), worktree=str(worktree()),
        brief=brief(repo, number, commit, args.db, args.reason, advice), title=f"#{number} advisor",
        request=f"fleet:{repo}#{number}:advisor:{advice}:{attempt}",
    )
    session, where, stage = asdict(started), {"repo": repo, "number": number}, f"Advising {advice}"
    if old is None:
        api("leases", {"action": "open", "role": "advisor", "stage": stage, "commit": commit, "session": session},
            **where)
    else:
        mine = {key: session[key] for key in owner}
        if {key: old["session"][key] for key in owner} != mine:
            api("leases", {"action": "replace", "role": "advisor", **{key: old["session"][key] for key in owner},
                           "session": session}, **where)
        api("leases", {"action": "stage", "role": "advisor", "stage": stage, "commit": commit, **mine}, **where)
        api("leases", {"action": "update", "role": "advisor", **mine}, **where)
        api("leases", {"action": "restart", "role": "advisor", "previously": old["restarts"], **mine}, **where)
    print(f"#{number} advisor · {started.route.split('/')[1]} started for advice {advice} ({session['dispatch']})")
    return 0


def brief(repo, number, commit, db, reason, advice):
    return "\n".join([
        f"/goal Diagnose {repo}#{number} at {commit} and post the diagnosis.",
        "Role: load the reviewer skill, but diagnose instead of reviewing.",
        f"You are advisor {advice} for {repo}#{number} at commit {commit}, in its coder's worktree. "
        "Edit and commit nothing: the coder writes every fix.",
        f"The coder's reason for asking: {reason}",
        "Read the issue, its REVIEW VERDICT: FIX comments and earlier Diagnosis: comments, the failing CI "
        "(`gh pr checks`), the diff against the base and the coder's handoff and progress files, then find the "
        "root cause.",
        *session_lines(repo, number, "advisor", db),
        "Write the cause, the fix plan and the tests that must fail first, then finish with one command, which "
        "posts a comment that starts `Diagnosis:`, tells the coder and ends your lease: "
        "fleet verdict DIAGNOSIS --body-file <findings file>",
    ])


def fail(message):
    print(f"fleet advise: {message}", file=sys.stderr)
    return 1
