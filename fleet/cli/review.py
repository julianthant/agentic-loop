"""fleet review: the coder starts one reviewer for its green head, or learns that its tier moves."""

import os
import re
import sys
from dataclasses import asdict
from pathlib import Path
from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE, pick_seat
from fleet.accounts.usage import check_accounts
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError
from fleet.loop.run.actions import Seat, launch_worker, session_lines
from fleet.loop.run.binding import require_run
from fleet.loop.run.inputs import ticket_kind
from fleet.orca import Orca, OrcaError
from fleet.store import Lease, LeaseSession
from fleet.store.accounts import AccountsStore, AccountsStoreError

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
FIX_LIMIT = 3
TASK_BRANCHES = ("task/", "feasibility/")
SHA = re.compile(r"[0-9a-f]{40}")


def add_parser(verbs):
    parser = verbs.add_parser("review", help="start this ticket's reviewer for a green head")
    parser.add_argument("commit", help="the full SHA of the pushed head to review")
    db = os.environ.get("FLEET_DB") or None
    parser.add_argument("--db", default=db, required=db is None,
                        help="project database the reviewer's lease update names (default: FLEET_DB)")
    session_arguments(parser, ("repo", "issue"))
    parser.set_defaults(run_review=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    if not SHA.fullmatch(args.commit):
        return fail("commit must be a full 40-character SHA")
    try:
        return review(args, owner)
    except (TrackingError, OrcaError, AccountsStoreError, ConfigError, OSError) as error:
        return fail(str(error))


def review(args, owner):
    repo, number, commit = args.repo, args.issue, args.commit
    issue = api("issues", repo=repo, number=number)["data"]
    leases = {row["role"]: row for row in issue.get("leases") or []}
    coder = leases.get("coder")
    if not coder or {key: coder["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the coder lease for #{number}")
    tier = coder["session"]["tier"]
    machine = load_machine()
    comments = trusted(issue.get("comments") or [])
    branch = re.search(r"^Branch: `([^`]+)`", issue.get("body") or "", re.M)
    projects = api("projects")
    runs = api("runs", repo=repo)
    workflow = next((p["task_ci_workflow"] for p in projects if p["repository"] == repo), None)
    if failed_rounds(comments, runs, workflow, branch and branch[1], list(machine["tiers"]), tier) >= FIX_LIMIT:
        return move_tier(repo, number, tier, machine["tiers"], owner)
    verdict = next((c["body"].splitlines()[0] for c in comments
                    if re.match(rf"REVIEW VERDICT: (PUSH|FIX) {commit}\s*$", c["body"].splitlines()[0])), None)
    if verdict:
        print(f"{commit[:7]} already has a verdict: {verdict}")
        return 0
    project = next((p for p in projects if p["repository"] == repo), None)
    if project is None:
        return fail(f"tracking does not serve {repo}")
    workflows = [w for w in (project["task_ci_workflow"], project.get("pr_ci_workflow")) if w]
    if problem := ci_problem(runs, workflows, commit):
        return fail(problem)

    old = leases.get("reviewer")
    if old and old["age_seconds"] < LEASE_DEAD_AGE:
        return fail(f"a live reviewer already holds #{number} for {(old['commit'] or '')[:7]}")
    kind = ticket_kind(issue.get("body"))
    store = AccountsStore(config_dir() / "accounts.sqlite3")
    check_accounts(store, machine)  # the pick uses Orca's usage as of now
    now = time()
    seat = pick_seat(
        tier, kind, "reviewer", machine["tiers"], store.list_accounts(now=now),
        [lease(row) for p in projects for row in api("leases", repo=p["repository"])], now=now,
        limits=machine["limits"], host=coder["session"]["host"], coder_route=coder["session"]["route"],
    )
    if seat.route is None and not seat.wait_reasons:
        print(f"#{number} is a UI ticket: it has no reviewer; green task CI clears it")
        return 0
    if seat.route is None:
        return fail("no free reviewer route: " + "; ".join(seat.wait_reasons))

    seat = Seat(seat.account.host, seat.account.account, seat.route, tier)
    # A rerun before the new lease is live repeats the key, so Orca replays that start instead of a second one.
    attempt = old["restarts"] + 1 if old else 0
    started = launch_worker(
        Orca(environment="local", timeout=60), store, machine, seat, run=require_run(store), worktree=str(worktree()),
        brief=brief(repo, number, commit, args.db), title=f"#{number} reviewer",
        request=f"fleet:{repo}#{number}:reviewer:{commit}:{attempt}",
    )
    session = asdict(started)
    where = {"repo": repo, "number": number}
    if old is None:
        api("leases", {"action": "open", "role": "reviewer", "stage": "Reviewing", "commit": commit,
                       "session": session}, **where)
    else:
        mine = {key: session[key] for key in owner}
        if {key: old["session"][key] for key in owner} != mine:
            api("leases", {"action": "replace", "role": "reviewer",
                           **{key: old["session"][key] for key in owner}, "session": session}, **where)
        api("leases", {"action": "stage", "role": "reviewer", "stage": "Reviewing", "commit": commit, **mine},
            **where)
        # The new session has not run lease update yet; without this it would look dead at once.
        api("leases", {"action": "update", "role": "reviewer", **mine}, **where)
        api("leases", {"action": "restart", "role": "reviewer", "previously": old["restarts"], **mine}, **where)
    model = started.route.split("/")[1]
    print(f"#{number} reviewer · {model} started for {commit[:7]} ({session['dispatch']})")
    return 0


def trusted(comments):
    return [c for c in comments if c.get("author_association") in TRUSTED and (c.get("body") or "").strip()]


def failed_rounds(comments, sample, workflow, branch, order, tier):
    """Failed fix rounds on tier since the last ruling: FIX verdicts tagged tier, and red task CI heads of the branch.

    A red head belongs to the tier the ticket was on when it ran; a tier moves up once it holds FIX_LIMIT rounds.
    shortcut: a tier changed by hand is not seen, so red heads before it count on the tier the count implies.
    """
    ruled, events = "", []
    for c in comments:
        lines = c["body"].splitlines()
        if lines[0].startswith("Ruling:"):
            ruled, events = c.get("created_at") or "", []
        elif lines[0].startswith("REVIEW VERDICT: FIX") and lines[1:2] and lines[1].startswith("Tier: "):
            events.append((c.get("created_at") or "", lines[1].removeprefix("Tier: ")))
    if not sample.get("stale") and isinstance(sample.get("data"), dict) and workflow and branch:
        heads = {row["head_sha"]: row.get("created_at") or "" for row in sample["data"].values()
                 if row.get("head_branch") == branch and Path(row.get("path") or "").name == workflow
                 and row.get("conclusion") == "failure" and (row.get("created_at") or "") > ruled}
        events += [(at, "red") for at in heads.values()]
    counts, current = {}, order[0]
    for _, tag in sorted(events, key=lambda event: event[0]):
        round_tier = current if tag == "red" else tag
        counts[round_tier] = counts.get(round_tier, 0) + 1
        if round_tier == current and counts[round_tier] >= FIX_LIMIT and order.index(current) + 1 < len(order):
            current = order[order.index(current) + 1]
    return counts.get(tier, 0)


def move_tier(repo, number, tier, tiers, owner):
    order = list(tiers)
    if tier in order and order.index(tier) + 1 < len(order):
        following = order[order.index(tier) + 1]
        print(f"#{number} has {FIX_LIMIT} failed fix rounds on tier {tier}: it moves to tier {following}. "
              f"Hand off to a {following} route ({', '.join(tiers[following])}); start no reviewer.")
        return 3
    question = (f"#{number}: {FIX_LIMIT} failed fix rounds on the top tier {tier}; "
                "decide how the ticket continues.")
    Orca(timeout=10).call("orchestration", "ask", "--from", owner["terminal"], "--question", question)
    print(f"#{number} has {FIX_LIMIT} failed fix rounds on the top tier {tier}: listed for a decision.")
    return 3


def ci_problem(sample, workflows, commit):
    """Return why no workflow is green for commit, or None; workflows[0] checks task branches, the rest the others."""
    if sample.get("stale") or not isinstance(sample.get("data"), dict):
        return "tracking has no fresh workflow runs"
    problems = []
    for workflow in workflows:
        # pr.yml also runs, thinly, on task/* and feasibility/* heads; it clears only the other branch kinds.
        runs = [row for row in sample["data"].values() if row.get("head_sha") == commit
                and Path(row.get("path") or "").name == workflow
                and (workflow == workflows[0] or not row.get("head_branch", "").startswith(TASK_BRANCHES))]
        if not runs:
            problems.append(f"no {workflow} run for {commit[:7]} yet")
            continue
        latest = max(runs, key=lambda row: (row.get("run_number") or 0, row.get("run_attempt") or 0))
        if latest.get("status") != "completed":
            problems.append(f"{workflow} for {commit[:7]} is still {latest.get('status')}")
        elif latest.get("conclusion") != "success":
            problems.append(f"{workflow} for {commit[:7]} is {latest.get('conclusion')}: {latest.get('html_url')}")
        else:
            print(f"{commit[:7]} is green on {workflow}")
            return None
    return "; ".join(problems)


def lease(row):
    return Lease(**{**row, "session": LeaseSession(**row["session"])})


def worktree():
    here = Path.cwd()
    return next((path for path in (here, *here.parents) if (path / ".git").exists()), here)


def brief(repo, number, commit, db):
    return "\n".join([
        f"/goal Review {repo}#{number} at {commit} and deliver the verdict.",
        "Role: load the reviewer skill.",
        f"You are the reviewer for {repo}#{number} at commit {commit}, in its coder's worktree. Edit nothing.",
        *session_lines(repo, number, "reviewer", db),
        "Finish with one command, which posts the verdict, tells the coder and ends your lease: "
        "fleet verdict PUSH|FIX --body-file <findings file>",
    ])


def fail(message):
    print(f"fleet review: {message}", file=sys.stderr)
    return 1
