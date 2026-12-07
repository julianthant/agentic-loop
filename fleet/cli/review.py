"""fleet review: the coder starts one reviewer for its green head."""

import os
import re
import sys
from dataclasses import asdict
from pathlib import Path
from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE, pick_seat
from fleet.accounts.usage import check_accounts
from fleet.cli import promote
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError
from fleet.github.checkout import git
from fleet.github.client import GitHubError
from fleet.github.tickets import TASK_BRANCHES, task_branch_problem
from fleet.loop.escalation import trusted
from fleet.loop.run.actions import (Seat, launch_worker, note_worker_refusal, saved_seat, stop_reserved_worker,
                                    worker_request, worker_start_key)
from fleet.loop.run.custody import settle_start
from fleet.loop.run.binding import require_run
from fleet.loop.run.briefs import reviewer_brief as brief
from fleet.loop.run.inputs import _branch, ticket_kind
from fleet.loop.run.seating import seatable
from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import retry_id
from fleet.orca.custody import host_lock
from fleet.orca.failure import settled_worker_start, worker_settled
from fleet.orca.launch import launched
from fleet.store import Lease, LeaseSession, head_author, lease_occupied, route_models
from fleet.orca.worker_environment import lease_environment
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.store.authors import legacy_coder_models

SHA = re.compile(r"[0-9a-f]{40}")
UNAUTHORED = ("no recorded coder session of #{number} can be shown to have authored {commit}: a session's starting "
              "HEAD is missing, Git cannot compare it, the recorded ancestry disagrees, or coder route history "
              "is unavailable")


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
        with host_lock(f"reviewer-{retry_id(f'{args.repo.casefold()}#{args.issue}')}"):
            return review(args, owner)
    except (TrackingError, OrcaError, AccountsStoreError, ConfigError, GitHubError, OSError) as error:
        return fail(str(error))


def review(args, owner):
    repo, number, commit = args.repo, args.issue, args.commit
    issue = api("issues", repo=repo, number=number)["data"]
    leases = {row["role"]: row for row in issue.get("leases") or []}
    coder = leases.get("coder")
    if not coder or {key: coder["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the coder lease for #{number}")
    tier = coder["session"]["tier"]
    comments = trusted(issue.get("comments") or [])
    if promote.due(issue, coder, repo, commit):
        return promote.handoff(args, owner, issue, coder)
    verdict = next((c["body"].splitlines()[0] for c in comments
                    if re.match(rf"REVIEW VERDICT: (PUSH|FIX) {commit}\s*$", c["body"].splitlines()[0])), None)
    if verdict:
        print(f"{commit[:7]} already has a verdict: {verdict}")
        return 0
    projects = api("projects")
    project = next((p for p in projects if p["repository"] == repo), None)
    if project is None:
        return fail(f"tracking does not serve {repo}")
    if not project.get("pr_ci_workflow"):
        if problem := head_branch_problem(api("heads", repo=repo), commit, _branch(issue.get("body"))):
            return fail(problem)
    workflows = [w for w in (project["task_ci_workflow"], project.get("pr_ci_workflow")) if w]
    if problem := ci_problem(api("runs", repo=repo), workflows, commit):
        return fail(problem)
    kind = ticket_kind(issue.get("body"))
    if kind.casefold() == "ui":
        print(f"#{number} is a UI ticket: it has no reviewer; green task CI clears it")
        return 0
    if "coder_sessions" not in issue:
        return fail(f"tracking does not record who authored #{number}'s heads; update it before starting a reviewer")
    sessions = issue["coder_sessions"]
    author = head_author(sessions, lambda base: contains(base, commit))
    base = sessions[0].get("base") if sessions else None
    legacy_base = base if author is None and base and contains(base, commit) is True else None
    legacy = sessions == [] or legacy_base is not None
    excluded_models = legacy_coder_models(coder.get("coder_routes"), coder["session"]["route"]) if legacy else route_models(author)
    attribution = {"legacy_base": legacy_base} if legacy_base else {"author_route": author}
    receipt = author or legacy_base
    if excluded_models is None:
        return fail(UNAUTHORED.format(number=number, commit=commit[:7]))

    machine = load_machine()
    store = AccountsStore(config_dir() / "accounts.sqlite3")
    orca = Orca(environment="local", timeout=60)
    where = {"repo": repo, "number": number}
    retirement_key = f"reviewer_retired:{repo.casefold()}#{number}"
    pending_key = f"reviewer_pending:{repo.casefold()}#{number}"
    retired = store.check_state(retirement_key)["result"] or {}
    old = leases.get("reviewer")
    settled = None
    if old:
        dispatch, terminal = (old["session"][name] for name in ("dispatch", "terminal"))
        if worker_settled(orca, None if launched(dispatch) else dispatch, terminal=terminal):
            if retired.get("dispatch") != dispatch:
                retired = {"checked_at": max(time(), retired.get("checked_at", 0) + 1), "dispatch": dispatch}
                store.record_check(retirement_key, retired)
            settled = dispatch
        elif lease_occupied(old.get("harness"), old["updated_at"], time(), LEASE_DEAD_AGE):
            pending = store.check_state(pending_key)["result"] or {}
            if (old["commit"] == commit and pending.get("review") == [dispatch, terminal, commit, receipt]
                    and (old["session"]["route"].split("/")[1] in excluded_models)
                    == old.get("same_model_fallback", False)):
                store.record_check(pending_key, {"checked_at": time()})
                print(f"#{number} reviewer already started for {commit[:7]} ({dispatch})")
                return 0
            return fail(f"a live reviewer already holds #{number} for {(old['commit'] or '')[:7]}")
    attempt = old["restarts"] + 1 if old else 0
    epoch = f":after:{retired['dispatch']}" if retired else ""
    run_id = require_run(store)
    claimed = claim(orca, store, where, owner, commit, f"fleet:{repo}#{number}:reviewer:{commit}:{attempt}{epoch}",
                    old and old["session"]["dispatch"])
    if isinstance(claimed, int):
        return claimed
    request = claimed
    retire_settled_start(orca, store, request)
    if not (seat := saved_seat(store, request)):
        check_accounts(store, machine)
        now = time()
        pick = pick_seat(
            tier, kind, "reviewer", machine["tiers"], seatable(store.list_accounts(now=now), machine),
            [lease(row) for p in projects for row in api("leases", repo=p["repository"])
             if row["session"]["dispatch"] != settled], now=now,
            limits=machine["limits"], host=coder["session"]["host"], author_models=excluded_models,
        )
        if pick.route is None:
            unclaim(where, owner, request)
            return fail("no free reviewer route: " + "; ".join(pick.wait_reasons), code=75)
        seat = Seat(pick.account.host, pick.account.account, pick.route, tier, same_model_fallback=pick.same_model_fallback)
    try:
        started = start_reviewer(
            orca, store, machine, seat, run=run_id, worktree=str(worktree()), excluded_models=excluded_models,
            brief=brief(repo, number, commit, args.db), title=f"#{number} reviewer",
            environment=lease_environment(repo, number, "reviewer", args.db), request=request,
        )
    except OrcaError as error:
        if getattr(error, "refused", False):
            unclaim(where, owner, request)
        raise
    session = asdict(started)
    fallback = {"same_model_fallback": True} if started.route.split("/")[1] in excluded_models else {}
    store.record_check(pending_key, {"review": [session["dispatch"], session["terminal"], commit, receipt],
                                     "checked_at": time()})
    try:
        if old is None:
            api("leases", {"action": "open", "role": "reviewer", "stage": "Reviewing", "commit": commit,
                           "session": session, "spawned_by": owner, "attempt": request,
                           "log": {"kind": "reviewer_started", "text": commit[:7]},
                           **(attribution if receipt else {}), **fallback}, **where)
        else:
            api("leases", {"action": "replace", "role": "reviewer", **{key: old["session"][key] for key in owner},
                           "session": session, "spawned_by": owner, "previously": old["restarts"], "stage": "Reviewing",
                           "commit": commit, "attempt": request, "log": {"kind": "reviewer_started", "text": commit[:7]},
                           **attribution, **fallback}, **where)
    except TrackingError as error:
        if "no longer holds" in str(error) and stop_reserved_worker(orca, store, request, session["dispatch"],
                                                                    session["terminal"]):
            unclaim(where, owner, request)
        raise
    store.record_check(pending_key, {"checked_at": time()})
    model = started.route.split("/")[1]
    print(f"#{number} reviewer · {model} started for {commit[:7]} ({session['dispatch']})")
    return 0


def claim(orca, store, where, owner, commit, request, expected):
    body = {"action": "claim", "role": "coder", **owner, "commit": commit, "request": request,
            **({"expected": expected} if expected else {})}
    reply = api("leases", body, **where)
    current = reply["attempt"]
    if not reply["admitted"] and current and (current["owner"], current["phase"]) == ("coder", "claimed"):
        if not settle_start(orca, store, current["request"]):
            return fail(f"the review attempt for {current['sha'][:7]} may still be starting; retry later", code=75)
        unclaim(where, owner, current["request"])
        reply = api("leases", body, **where)
        current = reply["attempt"]
    if not reply["admitted"]:
        held = f"the {current['owner']} review attempt for {current['sha'][:7]}" if current else "a live reviewer"
        return fail(f"{held} holds #{where['number']}", code=75)
    return current["request"]


def unclaim(where, owner, request):
    api("leases", {"action": "unclaim", "role": "coder", **owner, "request": request}, **where)


def retire_settled_start(orca, store, request):
    issued = worker_request(store, request)
    if store.check_state(worker_start_key(issued))["result"] and settled_worker_start(orca, retry_id(issued)):
        note_worker_refusal(store, request, issued)


def start_reviewer(orca, store, machine, seat, *, request, **launch):
    retire_settled_start(orca, store, request)
    try:
        return launch_worker(orca, store, machine, seat, request=request, **launch)
    except OrcaError as error:
        failed = getattr(error, "fleet_issued", None)
        if error.code != "request_mismatch" or not failed or not settled_worker_start(orca, retry_id(failed)):
            raise
        note_worker_refusal(store, request, failed)
        return launch_worker(orca, store, machine, seat, request=request, **launch)


def head_branch_problem(sample, commit, ticket_branch):
    if sample.get("stale") or not isinstance(sample.get("data"), dict):
        return None
    branches = [branch for branch, sha in sample["data"].items() if sha == commit]
    if ticket_branch in branches:
        return task_branch_problem(ticket_branch)
    if branches and not any(branch.startswith(TASK_BRANCHES) for branch in branches):
        return task_branch_problem(min(branches))
    return None


def ci_problem(sample, workflows, commit):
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


def contains(base, commit):
    code, _ = git(worktree(), "merge-base", "--is-ancestor", commit, base)
    return {0: True, 1: False}.get(code)


def worktree():
    here = Path.cwd()
    return next((path for path in (here, *here.parents) if (path / ".git").exists()), here)


def fail(message, *, code=1):
    print(f"fleet review: {message}", file=sys.stderr)
    return code
