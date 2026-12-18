"""Hand off a normal ticket after two failed attempts following advisor feedback."""

from dataclasses import asdict
from pathlib import Path
from functools import partial
from time import time
from types import SimpleNamespace

from fleet import journal
from fleet.accounts.pick import pick_seat
from fleet.accounts.usage import check_accounts
from fleet.cli.track import TrackingError, api
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError, load_project
from fleet.github.client import GitHub
from fleet.post_signature import lease_signature, unsigned
from fleet.loop.escalation import AFTER_ADVICE, escalations, evidence, trusted
from fleet.loop.run.actions import Seat, launch_with_base, stop_reserved_worker, worker_request, worker_start_key
from fleet.loop.run.custody import stop_confirmed
from fleet.loop.run.binding import require_run
from fleet.loop.run.briefs import ruling_lines, session_lines
from fleet.loop.run.followups import carries_authority, follow_up_brief
from fleet.loop.run.inputs import read_ticket, ticket_kind
from fleet.loop.run.resume import UNREADABLE, read_state, resume_lines, status_lines
from fleet.loop.run.seating import seatable
from fleet.orca import Orca
from fleet.orca.worker_environment import lease_environment
from fleet.store.accounts import AccountsStore

TRANSITION = "Transition: hard"


def promotion_brief(project, info, *, progress=None, base_branch=None):
    target = f"{project.repository}#{info.issue}"
    goal, limits = follow_up_brief(project, info, target)
    worktree = project.root if base_branch else None
    override_rulings = ruling_lines(progress, info.comments) if progress else []
    if progress is not None:
        try:
            state = read_state(progress, worktree, base_branch)
        except UNREADABLE:
            state = {}
    else:
        state = {}
    return "\n".join([
        goal or f"Implement {target} and hand off the pushed head with fleet done.",
        "Role: load the worker skill.",
        "Follow this repository's coder controls in README.md.",
        f"Continue as the hard-tier coder in the existing worktree on {info.branch}.",
        *override_rulings,
        *status_lines(info, state=state, worktree=worktree),
        *(resume_lines(progress, worktree, base_branch, state=state) if progress else ()),
        "Read roadmap's ticket progress.md and the full Diagnosis history on the issue before continuing.",
        *session_lines(),
        *limits,
    ])


def due(issue, coder, repo, commit):
    if coder["session"]["tier"] != "normal":
        return False
    comments = trusted(issue.get("comments") or [])
    if not any(row["body"].startswith("Diagnosis: round ") for row in comments):
        return False
    projects = api("projects")
    project = next((p for p in projects if p["repository"] == repo), None)
    if project is None:
        raise TrackingError(f"tracking does not serve {repo}")
    runs = api("runs", repo=repo)
    if runs.get("stale") or not isinstance(runs.get("data"), dict):
        raise TrackingError("tracking has no fresh workflow runs")
    _, info = read_ticket(issue)
    heads = api("heads", repo=repo)
    head = None if heads.get("stale") else (heads.get("data") or {}).get(info.branch)
    _, _, failed = evidence(comments, runs["data"].values(), tier="normal",
                            since=coder.get("tier_started_at") or coder["started_at"],
                            branch=info.branch, head=head if head == commit else None,
                            workflow=project["task_ci_workflow"])
    return len(failed) >= AFTER_ADVICE


def handoff(args, owner, issue, coder, *, locked=False):
    from fleet.cli.advise import release
    from fleet.cli.review import lease, worktree
    from fleet.loop.run.advisor import advisor_lock

    repo, number = args.repo, args.issue
    if issue.get("state") == "closed":
        raise TrackingError(f"#{number} is closed, so it is not handed to a new coder")
    if not locked:
        with advisor_lock(repo, number):
            return handoff(args, owner, issue, coder, locked=True)
    where = {"repo": repo, "number": number}
    current = {row["role"]: row for row in api("leases", **where)}
    session = current.get("coder", {}).get("session", {})
    if session.get("tier") != "normal" or any(session.get(key) != value for key, value in owner.items()):
        raise TrackingError(f"this session no longer owns the normal-tier coder lease for #{number}")

    machine = load_machine()
    accounts = AccountsStore(config_dir() / "accounts.sqlite3")
    key = f"fleet:{repo}#{number}:promotion:{owner['dispatch']}"
    reserved = accounts.check_state(worker_start_key(worker_request(accounts, key)))["result"]
    if reserved:
        seat = Seat(reserved["host"], reserved["account"], reserved["route"], reserved["tier"])
    else:
        check_accounts(accounts, machine)
        now = time()
        occupied = [lease(row) for p in api("projects") for row in api("leases", repo=p["repository"])
                    if not (p["repository"] == repo and row["issue"] == number and row["role"] == "advisor")]
        pick = pick_seat("hard", ticket_kind(issue.get("body")), "coder", machine["tiers"],
                         seatable(accounts.list_accounts(now=now), machine), occupied, now=now, limits=machine["limits"],
                         host=coder["session"]["host"], split=machine.get("split"))
        if pick.route is None:
            print("waiting: no free hard-tier coder seat; " + "; ".join(pick.wait_reasons))
            return 75
        seat = Seat(pick.account.host, pick.account.account, pick.route, "hard")

    run = require_run(accounts)
    orca = Orca(environment="local", timeout=60)
    release(orca, current.get("advisor"), args.db, where)
    _, info = read_ticket(issue)
    project = SimpleNamespace(repository=repo, root=worktree())
    root = Path(args.db).absolute().parent.parent
    try:
        base_branch = load_project(root)["base_branch"]
    except (ConfigError, OSError):
        base_branch = None
    brief = promotion_brief(project, info, progress=journal.progress_file(root, number), base_branch=base_branch)
    started, _ = launch_with_base(orca, accounts, machine, seat, run=run, worktree=str(worktree()),
                                  brief=brief, title=f"#{number} coder", request=key,
                                  authority=partial(carries_authority, project, info),
                                  environment=lease_environment(repo, number, "coder", args.db))
    comments = escalations(trusted(issue.get("comments") or []))
    ordinal = max(max(comments, default=0), coder.get("escalations", 0))
    reason = "handoff to hard after two failed rounds following advice"
    latest = unsigned(comments.get(ordinal, {}).get("body", ""))
    if latest != f"Escalation {ordinal}: {reason}\n{TRANSITION}":
        ordinal += 1
        GitHub().comment(repo, number, f"Escalation {ordinal}: {reason}\n{TRANSITION}", by=lease_signature(coder))
    try:
        api("leases", {"action": "promote", "role": "coder", "session": asdict(started),
                       "number": ordinal, "reason": reason, **owner,
                       "log": {"kind": "handed_off", "text": "promoted to the hard tier"}}, **where)
    except TrackingError:
        live = next((row["session"] for row in api("leases", **where) if row["role"] == "coder"), None)
        if live != asdict(started):
            if live != coder["session"]:
                stop_reserved_worker(orca, accounts, key, started.dispatch, started.terminal)
            raise
    api("cards", {"field": "agent", "value": started.route}, **where)
    print(f"#{number} handed off to its hard-tier coder", flush=True)
    stop_confirmed(orca, accounts, owner["dispatch"], owner["terminal"])
    return 0
