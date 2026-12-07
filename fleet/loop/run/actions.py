import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from time import time

from fleet.accounts.pick import account_limit, zero_sessions
from fleet.accounts.usage import hold_for_quota, sign_in_refused
from fleet.config.machine import orca_account
from fleet.github.checkout import git
from fleet.github.client import GitHubError, gh
from fleet.loop.run.binding import coordinator
from fleet.loop.run.briefs import goal_first_brief, handoff_path, worker_brief
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.launch import launch_operation, launched
from fleet.orca.worker_environment import lease_environment, publish_environment
from fleet.store import LeaseExists, LeaseSession, open_project, record_session_base
from fleet.store.accounts import SIGN_IN_REQUIRED, AccountKey

GONE = {"dispatch_not_found", "dispatch_inactive"}
LIMIT_SCREEN = re.compile(r"usage limit|hit your limit|limit reached|quota exceeded|out of credits", re.IGNORECASE)
LIMIT_LINES = 15
QUOTA_HOLD = 60 * 60
SIGN_IN_COOLDOWN = 30 * 60
MANAGED_LEASE_ROUTES = ("claude/", "codex/")


class SignInRefused(OrcaError):
    pass


@dataclass(frozen=True)
class Project:
    repository: str
    root: Path
    database: Path
    base_branch: str
    hosts: dict
    work_dir: str | None = None


@dataclass(frozen=True)
class Seat:
    host: str
    account: str
    route: str
    tier: str
    claim: str = ""


def account_tag(account):
    return hashlib.sha256(account.encode()).hexdigest()[:6]


def claim_text(seat):
    return f"claim {seat.claim} {seat.host} {seat.route} {account_tag(seat.account)}"


def read_claim(agent):
    words = (agent or "").split()
    return tuple(words[1:]) if len(words) == 5 and words[0] == "claim" else None


def claimed_seat(agent, accounts, tier, limits):
    claim = read_claim(agent)
    if claim is None:
        return None
    token, host, route, tag = claim
    for account in accounts:
        if (account.key.host, account.key.agent) == (host, route.split("/")[0]) and \
                account_tag(account.key.account) == tag:
            if zero_sessions(limits.get(account.key.account, {}), route):
                return None
            return Seat(host, account.key.account, route, tier, token)
    return None


def request_key(project, action, *, claim=None, lease=None):
    life = f"claim-{claim}" if action.kind == "start" else f"{lease.started_at!r}:{action.attempt}"
    return f"fleet:{project.repository}#{action.issue}:{action.role}:{life}"


def _refusal_kind(request):
    return f"worker_refusal:{request}"


def worker_request(accounts, request):
    count = (accounts.check_state(_refusal_kind(request))["result"] or {}).get("count") or 0
    return request if not count else f"{request}:retry:{count}"


def worker_start_key(issued):
    return f"worker_start:{retry_id(issued)}"


def note_worker_refusal(accounts, request):
    kind = _refusal_kind(request)
    prior = accounts.check_state(kind)["result"] or {}
    checked_at = max(time(), float(prior.get("checked_at") or 0)) + 1
    accounts.record_check(kind, {"checked_at": checked_at, "count": int(prior.get("count") or 0) + 1})


def off_loop_host(host, agent, machine):
    return agent in machine.get("goal_first", ()) and host != machine["accounts"].get("local_host", "local")


def launch_worker(orca, accounts, machine, seat, **launch):
    session, _ = launch_with_base(orca, accounts, machine, seat, **launch)
    return session


def launch_with_base(orca, accounts, machine, seat, *, run, worktree, brief, title, request, excluded_models=(),
                     environment=None, prepare=None):
    current = getattr(orca, "coordinator", None)
    if current:
        orca.coordinator = coordinator(accounts) or current
    for attempt in range(2):
        session, seat, base = launch_attempt(orca, accounts, machine, seat, run=run, worktree=worktree, brief=brief,
                                             title=title, request=request, attempt=attempt,
                                             excluded_models=excluded_models, prepare=prepare)
        if session is not None:
            if environment is not None:
                publish_environment(orca, accounts, session, environment, run=run if launched(session.dispatch) else None)
            return session, base
    failure = OrcaError("Fleet could not verify the leased account for either worker. Both workers were stopped.")
    failure.refused = True
    raise failure


def launch_attempt(orca, accounts, machine, seat, *, run, worktree, brief, title, request, attempt, excluded_models,
                   prepare=None):
    issued = worker_request(accounts, request)
    key = worker_start_key(issued)
    saved = accounts.check_state(key)["result"]
    if saved:
        if (saved["run"], saved["host"]) != (run, seat.host):
            raise OrcaError("this worker request belongs to a different Run or host")
        seat = Seat(saved["host"], saved["account"], saved["route"], saved["tier"])
        account = saved["orca_account"]
    else:
        account = orca_account(machine, seat.account)
    agent, model, effort = seat.route.split("/")
    if model in excluded_models:
        raise OrcaError(f"reserved worker route {seat.route} uses a model that held the coder lease")
    if saved:
        goal_first, operation, prompt = "operation" in saved, saved.get("operation"), saved.get("brief", brief)
    else:
        prompt = brief
        goal_first = agent in machine.get("goal_first", ())
        if goal_first and off_loop_host(seat.host, agent, machine):
            raise OrcaError(f"{agent} starts with /goal only on the loop host, not on {seat.host}")
        operation = launch_operation(issued, int(time() * 1000)) if goal_first else None
        if goal_first:
            prompt = goal_first_brief(brief)
    intent = {"run": run, "host": seat.host, "account": seat.account, "route": seat.route, "tier": seat.tier,
              "orca_account": account, **({"operation": operation, "brief": prompt} if goal_first else {})}

    reserved_here, base = False, None

    def reserve():
        nonlocal reserved_here, base
        prior = accounts.check_state(key)["result"]
        if prior is None:
            if any(row.key == account_key(seat) and row.reason == SIGN_IN_REQUIRED for row in accounts.list_accounts()):
                raise SignInRefused(SIGN_IN_REQUIRED)
            first = intent | ({"base": prepare()} if prepare else {}) | {"checked_at": time()}
            prior = accounts.record_first(key, first)
        if {name: value for name, value in prior.items() if name not in ("checked_at", "execution_host", "base")} != intent:
            raise OrcaError("this worker request already reserved a different seat or way of starting; retry it")
        base = prior.get("base")
        reserved_here = True

    def note_host(host):
        prior = accounts.check_state(key)["result"]
        accounts.record_check(key, prior | {"execution_host": host, "checked_at": max(time(), prior["checked_at"]) + 1})

    try:
        started = orca.start_worker(
            worktree=worktree, agent=agent, model=model, effort=None if effort == "-" else effort,
            account=account, run=run, brief=prompt, title=f"{title} · {model}", request=issued, before_start=reserve,
            reselect=attempt > 0, goal_first=goal_first, operation=operation,
            launch_host=(saved or {}).get("execution_host"), note_host=note_host,
        )
    except OrcaError as error:
        if error.refused and not reserved_here and accounts.check_state(key)["result"] is not None:
            error.refused = False
        if error.refused:
            note_worker_refusal(accounts, request)
            if sign_in_refused(str(error)) or sign_in_refused((error.code or "").replace("_", " ")):
                accounts.record_sign_in_hold(account_key(seat), until=time() + SIGN_IN_COOLDOWN)
        raise
    ran_on = started["account"]
    if ran_on == account:
        return LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route,
                            seat.tier), seat, base
    refuse_misrouted(orca, accounts, request, started, intent | {"ran_on": ran_on})
    return None, seat, None


def refuse_misrouted(orca, accounts, request, started, record):
    orca.stop_worker(started["dispatch"], terminal=started["terminal"])
    note_worker_refusal(accounts, request)
    accounts.record_check(f"account_mismatch:{started['dispatch']}", record | {"checked_at": time()})


def start_worker(orca, accounts, project, info, seat, action, key, *, run, machine, tracking_url=None,
                 answers=(), fenced=lambda: True):
    path = orca.ensure_worktree(repo=project.hosts[seat.host], branch=info.branch,
                                base=project.base_branch)
    remote = seat.host != machine["accounts"].get("local_host", "local")
    return launch_with_base(
        orca, accounts, machine, seat, run=run, worktree=path,
        brief=worker_brief(project, info, restarted=action.kind == "restart", answers=answers,
                           remote_worktree=path if remote else None),
        title=f"#{info.issue} coder", request=key,
        environment=lease_environment(project.repository, info.issue, "coder", project.database,
                                      remote_worktree=path if remote else None, tracking_url=tracking_url),
        prepare=(lambda: worktree_head(orca, path) if fenced() else None) if action.role == "coder" else None,
    )


def start(tracking, orca, accounts, project, info, seat, action, *, run, machine):
    tracking.write_card(project.repository, action.issue, "agent", claim_text(seat))
    tracking.write_card(project.repository, action.issue, "stage", "Coding")
    remote = seat.host != machine["accounts"].get("local_host", "local")
    try:
        session, base = start_worker(orca, accounts, project, info, seat, action,
                                     request_key(project, action, claim=seat.claim),
                                     run=run, machine=machine, tracking_url=tracking.url if remote else None)
    except OrcaError as error:
        if error.refused or isinstance(error, SignInRefused):
            tracking.write_card(project.repository, action.issue, "agent", None)
        raise
    with open_project(project.database, accounts=machine["accounts"]) as store:
        try:
            store.open_lease(action.issue, "coder", repository=project.repository, stage="Coding",
                             session=session, managed=session.route.startswith(MANAGED_LEASE_ROUTES))
        except LeaseExists:
            pass
        record_session_base(store, action.issue, session.dispatch, base)
    write_lease_card(tracking, project, action.issue, session.route)


def fence(orca, session):
    if orca is None:
        return False
    try:
        orca.stop_worker(session.dispatch, terminal=session.terminal)
    except OrcaError as error:
        return error.code in GONE
    return True


def worktree_head(orca, path):
    if getattr(orca, "environment", None) in (None, "local"):
        code, head = git(path, "rev-parse", "--verify", "HEAD")
    else:
        code, head = orca.terminal_output(["git", "-C", str(path), "rev-parse", "--verify", "HEAD"], orca.timeout)
    head = (head or "").strip()
    return head if code == 0 and re.fullmatch("[0-9a-f]{40}", head) else None


def write_lease_card(tracking, project, issue, route):
    tracking.write_card(project.repository, issue, "agent", route)
    tracking.write_card(project.repository, issue, "status", "In Progress")


def restart(orca, old_orca, accounts, project, info, seat, action, lease, *, run, machine, now=time, tracking_url=None):
    old = lease.session
    stopped = screen_stop(old_orca, lease) if old_orca is not None else None
    if stopped == SIGN_IN_REQUIRED:
        accounts.record_sign_in_hold(account_key(old), now=now())
        if account_key(seat) == account_key(old):
            raise SignInRefused(SIGN_IN_REQUIRED)
    elif stopped:
        for account in accounts.list_accounts():
            if (account.key.host, account.key.agent, account.key.account) == (
                    old.host, old.route.split("/")[0], old.account):
                hold_for_quota(accounts, account.key, resets_at=now() + QUOTA_HOLD)
                if (seat.host, seat.account, seat.route.split("/")[0]) == (
                        account.key.host, account.key.account, account.key.agent):
                    raise RuntimeError("the chosen account just reached its limit; the retry picks another")
    key = request_key(project, action, lease=lease)
    with open_project(project.database, accounts=machine["accounts"]) as store:
        answers = [answer for _, answer in store.freeze_brief(lease, key)]
    session, base = start_worker(orca, accounts, project, info, seat, action, key,
                                 run=run, machine=machine, tracking_url=tracking_url, answers=answers,
                                 fenced=lambda: old.host == seat.host and fence(old_orca, old))
    with open_project(project.database, accounts=machine["accounts"]) as store:
        store.bind_launch(key, session.dispatch)
        transferred = store.restart_session(lease, session, managed=session.route.startswith(MANAGED_LEASE_ROUTES))
        already_accepted = not transferred and any(
            row.issue == lease.issue and row.role == lease.role and row.session == session for row in store.list_leases()
        )
    if not transferred and not already_accepted:
        orca.stop_worker(session.dispatch, terminal=session.terminal)
        raise RuntimeError("the lease changed before the restart could finish")
    with open_project(project.database, accounts=machine["accounts"]) as store:
        record_session_base(store, lease.issue, session.dispatch, base)
    if old_orca is not None and old.dispatch != session.dispatch:
        try:
            old_orca.stop_worker(old.dispatch, terminal=old.terminal)
        except OrcaError:
            pass
    return session


def screen_stop(orca, lease):
    try:
        screen = "\n".join(orca.read_tail(lease.session.terminal, lines=LIMIT_LINES))
    except Exception:
        return None
    if sign_in_refused(screen, screen=True):
        return SIGN_IN_REQUIRED
    return "usage-limit stop on the session" if LIMIT_SCREEN.search(screen) else None


def account_key(session):
    return AccountKey(session.host, session.route.split("/")[0], session.account)


def switch_reason(orca, store, lease, account, now, *, dead):
    reason = account and account_limit(account, lease.session.route, now)
    stopped = screen_stop(orca, lease) if not reason and not dead else None
    if stopped == SIGN_IN_REQUIRED:
        store.record_sign_in_hold(account_key(lease.session), now=now)
        return stopped
    if stopped and account:
        hold_for_quota(store, account.key, resets_at=now + QUOTA_HOLD, now=now)
    return (reason or stopped) if not dead or reason == SIGN_IN_REQUIRED else None


def pr_mid_merge(repository, branch):
    try:
        done = gh(["pr", "view", branch, "-R", repository, "--json", "state,autoMergeRequest"], None)
        view = json.loads(done.stdout)
    except (GitHubError, ValueError):
        return True
    return done.returncode != 0 or (view.get("state") == "OPEN" and bool(view.get("autoMergeRequest")))


def record_switch(accounts, project, lease, reason, seat, now, *, local):
    accounts.record_check(f"switch:{project.repository}#{lease.issue}", {
        "checked_at": now, "from": lease.session.account, "reason": reason, "to": seat.account, "route": seat.route})
    progress = project.root / "roadmap" / "tickets" / str(lease.issue) / "progress.md"
    if local and progress.parent.is_dir():
        with progress.open("a", encoding="utf-8") as file:
            file.write(f"\n- Account switch: {lease.session.account} -> {seat.account} ({reason}); "
                       f"restarted in this worktree on {seat.route}.\n")


def prompt(orca, project, action, lease):
    message = ("Fleet is waiting for your next turn. Continue your ticket or report the blocker with fleet ask."
               if (lease.harness or {}).get("turn") else "Your lease is ten minutes old: run fleet lease update now.")
    orca.send_text(lease.session.terminal, message)
    with open_project(project.database) as store:
        store.mark_prompted(action.issue, action.role)


def tell_to_hand_off(orca, lease, reason):
    orca.send_text(lease.session.terminal, (
        f"Account over its usage threshold ({reason}); it keeps only its oldest session. Finish your current step, "
        "write a handoff with /handoff, then run fleet handoff --file <that handoff>. If it prints waiting:, do no "
        "more work and end your turn: the loop texts you again when a seat frees, and you still answer its "
        "lease prompts with fleet lease update."))


def tell_to_resume(orca, lease):
    orca.send_text(lease.session.terminal, (
        "Your account no longer has to give up this session: carry on working on your ticket."))


def tell_to_write_handoff(orca, lease, reason):
    orca.send_text(lease.session.terminal, (
        f"Account near its limit ({reason}): write your handoff with /handoff to "
        f"{handoff_path('', lease.issue, lease.role)} in your FLEET_PROJECT folder now, then keep working until the "
        "limit stops you. The session that restarts the ticket continues from it."))
