"""fleet advise: the hard-tier coder asks its top-tier advisor, which keeps its lease for follow-ups."""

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
from fleet.github.client import GitHub, GitHubError
from fleet.loop.run.actions import Seat, launch_worker, session_lines
from fleet.loop.run.binding import require_run
from fleet.loop.run.inputs import ticket_kind
from fleet.orca import Orca, OrcaError
from fleet.store.accounts import AccountsStore, AccountsStoreError

WAITING = 75


def add_parser(verbs):
    parser = verbs.add_parser("advise", help="ask this ticket's top-tier advisor; the coder keeps its lease")
    parser.add_argument("commit", nargs="?", help="the full SHA of the coder's current head")
    parser.add_argument("--reason", help="one line: what the coder tried and why it is stuck")
    parser.add_argument("--done", action="store_true", help="release the advisor: the coder needs no more advice")
    db = os.environ.get("FLEET_DB") or None
    parser.add_argument("--db", default=db, required=db is None,
                        help="project database the advisor's lease update names (default: FLEET_DB)")
    session_arguments(parser, ("repo", "issue"))
    parser.set_defaults(run_advise=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    if not args.done and not (args.reason and args.commit and SHA.fullmatch(args.commit)):
        return fail("give the full 40-character head SHA and --reason, or --done")
    try:
        return advise(args, owner)
    except (TrackingError, OrcaError, AccountsStoreError, ConfigError, GitHubError, OSError) as error:
        return fail(str(error))


def advise(args, owner):
    repo, number = args.repo, args.issue
    issue = api("issues", repo=repo, number=number)["data"]
    leases = {row["role"]: row for row in issue.get("leases") or []}
    coder = leases.get("coder")
    if not coder or {key: coder["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the coder lease for #{number}")
    if coder["session"]["tier"] != "hard":
        return fail(f"only a hard-tier coder asks the advisor; #{number}'s coder is on {coder['session']['tier']}")
    old = leases.get("advisor")
    where = {"repo": repo, "number": number}
    if args.done:
        if old:
            end(old, where)
        print(f"#{number} advisor released" if old else f"#{number} has no advisor")
        return 0
    comments = trusted(issue.get("comments") or [])
    if old and old["age_seconds"] < LEASE_DEAD_AGE:
        url = escalate(repo, number, comments, args.reason, args.commit)
        Orca(timeout=10).send_text(
            old["session"]["terminal"],
            f"Follow-up from the coder for #{number}: {url} Answer with fleet verdict DIAGNOSIS --body-file <findings file>.")
        print(f"#{number} advisor asked again: {url}")
        return 0
    machine = load_machine()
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
        print("waiting: no free advisor seat; run fleet advise again at your next lease renewal: "
              + "; ".join(seat.wait_reasons))
        return WAITING
    url = escalate(repo, number, comments, args.reason, args.commit)
    seat = Seat(seat.account.host, seat.account.account, seat.route, top)
    attempt = old["restarts"] + 1 if old else 0
    started = launch_worker(
        Orca(environment="local", timeout=60), store, machine, seat, run=require_run(store), worktree=str(worktree()),
        brief=brief(repo, number, args.commit, args.db, args.reason, url),
        title=f"#{number} advisor", request=f"fleet:{repo}#{number}:advisor:{attempt}",
    )
    session = asdict(started)
    if old is None:
        api("leases", {"action": "open", "role": "advisor", "stage": "Advising", "commit": args.commit,
                       "session": session}, **where)
    else:
        mine = {key: session[key] for key in owner}
        if {key: old["session"][key] for key in owner} != mine:
            api("leases", {"action": "replace", "role": "advisor", **{key: old["session"][key] for key in owner},
                           "session": session}, **where)
        api("leases", {"action": "stage", "role": "advisor", "stage": "Advising", "commit": args.commit, **mine}, **where)
        api("leases", {"action": "update", "role": "advisor", **mine}, **where)
        api("leases", {"action": "restart", "role": "advisor", "previously": old["restarts"], **mine}, **where)
    print(f"#{number} advisor · {started.route.split('/')[1]} started ({session['dispatch']}): {url}")
    return 0


def end(advisor, where):
    session = advisor["session"]
    api("leases", {"action": "delete", "role": "advisor", "dispatch": session["dispatch"],
                   "terminal": session["terminal"]}, **where)
    try:
        Orca(timeout=10).stop_worker(session["dispatch"], terminal=session["terminal"])
    except OrcaError:  # the advisor may already be gone
        pass


def escalate(repo, number, comments, reason, commit):
    """Post the coder's request as the next Escalation comment, or reuse the unanswered one a rerun finds."""
    asked = [c for c in comments if c["body"].startswith("Escalation ")]
    answered = sum(1 for c in comments if c["body"].startswith("Diagnosis:"))
    heading = f"Escalation {len(asked)}: {reason}"
    if asked and len(asked) > answered and asked[-1]["body"].splitlines()[0] == heading:
        return asked[-1].get("html_url")
    return GitHub().comment(repo, number, f"Escalation {len(asked) + 1}: {reason}\nHead: {commit}")


def brief(repo, number, commit, db, reason, url):
    return "\n".join([
        f"/goal Advise the coder of {repo}#{number}: answer each Escalation with a Diagnosis until it releases you.",
        "Role: load the reviewer skill, but diagnose instead of reviewing.",
        f"You are the advisor for {repo}#{number}, in its coder's worktree; its head was {commit}. "
        "Edit, commit, push, review and merge nothing: the coder writes every fix.",
        f"The coder's request: {reason} ({url})",
        "Read the issue, its REVIEW VERDICT: FIX comments, every Escalation and Diagnosis comment so far, the "
        "failing CI (`gh pr checks`), the diff against the base and the coder's handoff and progress files, then "
        "find the root cause.",
        *session_lines(repo, number, "advisor", db),
        "Write the cause, the fix plan and the tests that must fail first, then run: "
        "fleet verdict DIAGNOSIS --body-file <findings file>. It posts a comment that starts `Diagnosis:` and "
        "tells the coder. Then end your turn and stay available: follow-ups reach you as messages, each answered "
        "the same way, and you keep answering lease prompts with fleet lease update until the coder releases you.",
    ])


def fail(message):
    print(f"fleet advise: {message}", file=sys.stderr)
    return 1
