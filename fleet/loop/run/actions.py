import hashlib
import json
import re
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE, account_limit, account_route, seat_blocker, zero_sessions
from fleet.accounts.usage import hold_for_quota, provider_unreachable, sign_in_refused, unreachable_line
from fleet.config.machine import orca_account
from fleet.github.client import GitHubError, gh
from fleet.loop.run.binding import coordinator
from fleet.loop.run.briefs import goal_first_brief, handoff_path, worker_brief
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.launch import launch_operation, launched
from fleet.orca.worker_environment import lease_environment, publish_environment
from fleet.store import LeaseExists, LeaseSession, StoreError, lease_occupied, open_project, seats
from fleet.store.accounts import SIGN_IN_REQUIRED, UNREACHABLE, AccountKey

LIMIT_SCREEN = re.compile(r"usage limit|hit your limit|limit reached|quota exceeded|out of credits", re.IGNORECASE)
LIMIT_LINES = 15
QUOTA_HOLD = 60 * 60
SIGN_IN_COOLDOWN = 30 * 60
MANAGED_LEASE_ROUTES = ("claude/", "codex/")


class AccountHeld(OrcaError):
    pass


class SignInRefused(AccountHeld):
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


def worker_request(accounts, request):
    return seats.issued_request(request, accounts.check_state(seats.refusal_kind(request))["result"])


def worker_start_key(issued):
    return f"worker_start:{retry_id(issued)}"


def note_worker_refusal(accounts, request, issued, *, dispatch=None):
    accounts.retire_start(request, issued, worker_start_key(issued), time(), dispatch)


def stop_reserved_worker(orca, accounts, request, dispatch, terminal):
    orca.stop_worker(dispatch, terminal=terminal)
    note_worker_refusal(accounts, request, worker_request(accounts, request), dispatch=dispatch)


def off_loop_host(host, agent, machine):
    return agent in machine.get("goal_first", ()) and host != machine["accounts"].get("local_host", "local")


def launch_worker(orca, accounts, machine, seat, *, run, worktree, brief, title, request, excluded_models=(),
                  environment=None, occupant=None):
    if occupant is None and environment and environment.get("FLEET_DB"):
        occupant = (environment["FLEET_DB"], int(environment["FLEET_ISSUE"]), environment["FLEET_ROLE"])
    if occupant:
        occupant = (str(Path(occupant[0]).resolve()), *occupant[1:])
    current = getattr(orca, "coordinator", None)
    if current:
        orca.coordinator = coordinator(accounts) or current
    for attempt in range(2):
        session, seat = launch_attempt(orca, accounts, machine, seat, run=run, worktree=worktree, brief=brief,
                                       title=title, request=request, attempt=attempt, excluded_models=excluded_models,
                                       occupant=occupant)
        if session is not None:
            if environment is not None:
                publish_environment(orca, accounts, session, environment, run=run if launched(session.dispatch) else None)
            return session
    failure = OrcaError("Fleet could not verify the leased account for either worker. Both workers were stopped.")
    failure.refused = True
    raise failure


def launch_attempt(orca, accounts, machine, seat, *, run, worktree, brief, title, request, attempt, excluded_models,
                   occupant=None):
    issued = worker_request(accounts, request)
    key = worker_start_key(issued)
    saved = accounts.check_state(key)["result"]
    if saved:
        if (saved["run"], saved["host"]) != (run, seat.host):
            raise OrcaError("this worker request belongs to a different Run or host")
        seat = Seat(saved["host"], saved["account"], saved["route"], saved["tier"])
        account = saved["orca_account"]
    else:
        seat = replace(seat, route=account_route(seat.route, machine["limits"].get(seat.account, {})))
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

    reserved_here = False

    def reserve():
        nonlocal reserved_here
        now = time()
        prior, held = accounts.admit(
            key, intent | {"checked_at": now}, account_key(seat), seat.route, now=now, base=request, issued=issued,
            occupancy=partial(live_seats, occupant, now, machine["accounts"]), slot=occupant,
            decide=lambda usage, occupied: seat_blocker(usage, seat.route, occupied, machine["limits"], now),
        )
        if held == seats.RETIRED:
            raise OrcaError(held)
        if held == SIGN_IN_REQUIRED:
            raise SignInRefused(held)
        if held:
            raise AccountHeld(held)
        if prior is not None and {name: value for name, value in prior.items()
                                  if name not in ("checked_at", "execution_host")} != intent:
            raise OrcaError("this worker request already reserved a different seat or way of starting; retry it")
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
        error.fleet_issued = issued
        if error.refused and not reserved_here and accounts.check_state(key)["result"] is not None:
            error.refused = False
        if error.refused:
            note_worker_refusal(accounts, request, issued)
            text = f"{error} {(error.code or '').replace('_', ' ')}"
            if provider_unreachable(text):
                accounts.record_unreachable(account_key(seat), at=time())
            elif sign_in_refused(text):
                accounts.record_sign_in_hold(account_key(seat), until=time() + SIGN_IN_COOLDOWN)
        raise
    if worker_request(accounts, request) != issued:
        raise OrcaError(seats.RETIRED)
    accounts.reservations(seats.note_dispatch, key, started["dispatch"])
    ran_on = started["account"]
    if ran_on == account:
        return LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route,
                            seat.tier), seat
    orca.stop_worker(started["dispatch"], terminal=started["terminal"])
    note_worker_refusal(accounts, request, issued)
    accounts.record_check(f"account_mismatch:{started['dispatch']}", intent | {"ran_on": ran_on, "checked_at": time()})
    return None, seat


def live_seats(occupant, now, configured, databases, candidates):
    if occupant is not None and occupant[0] not in databases:
        raise AccountHeld("tracking does not serve this worker's project")
    occupied, matched = [], set()
    for database in databases:
        if not Path(database).is_file():
            raise AccountHeld("a served project's lease database is unavailable")
        try:
            with open_project(database, accounts=configured) as store:
                leases = store.list_leases()
        except StoreError as error:
            raise AccountHeld("a served project's lease database is unreadable") from error
        current = {((database, lease.issue, lease.role), lease.session.dispatch) for lease in leases}
        matched.update(candidates & current)
        matched.update(seats.prior_matches(database, {item for item in candidates - current if item[0][0] == database}))
        occupied.extend(
            (lease.session.route.split("/")[0], lease.session.account, lease.session.route)
            for lease in leases
            if (database, lease.issue, lease.role) != occupant
            and lease_occupied(lease.harness, lease.updated_at, now, LEASE_DEAD_AGE))
    return occupied, matched


def start_worker(orca, accounts, project, info, seat, action, key, *, run, machine, tracking_url=None):
    path = orca.ensure_worktree(repo=project.hosts[seat.host], branch=info.branch,
                                base=project.base_branch)
    remote = seat.host != machine["accounts"].get("local_host", "local")
    return launch_worker(
        orca, accounts, machine, seat, run=run, worktree=path,
        brief=worker_brief(project, info, restarted=action.kind == "restart", remote_worktree=path if remote else None),
        title=f"#{info.issue} coder", request=key, occupant=(str(Path(project.database).absolute()), info.issue, "coder"),
        environment=lease_environment(project.repository, info.issue, "coder", project.database,
                                      remote_worktree=path if remote else None, tracking_url=tracking_url),
    )


def start(tracking, orca, accounts, project, info, seat, action, *, run, machine):
    tracking.write_card(project.repository, action.issue, "agent", claim_text(seat))
    tracking.write_card(project.repository, action.issue, "stage", "Coding")
    remote = seat.host != machine["accounts"].get("local_host", "local")
    try:
        session = start_worker(orca, accounts, project, info, seat, action, request_key(project, action, claim=seat.claim),
                               run=run, machine=machine, tracking_url=tracking.url if remote else None)
    except OrcaError as error:
        if error.refused or isinstance(error, AccountHeld):
            tracking.write_card(project.repository, action.issue, "agent", None)
        raise
    with open_project(project.database, accounts=machine["accounts"]) as store:
        try:
            store.open_lease(action.issue, "coder", repository=project.repository, stage="Coding",
                             session=session, managed=session.route.startswith(MANAGED_LEASE_ROUTES))
        except LeaseExists:
            pass
    write_lease_card(tracking, project, action.issue, session.route)


def write_lease_card(tracking, project, issue, route):
    tracking.write_card(project.repository, issue, "agent", route)
    tracking.write_card(project.repository, issue, "status", "In Progress")


def restart(orca, old_orca, accounts, project, info, seat, action, lease, *, run, machine, now=time, tracking_url=None):
    old = lease.session
    stopped = screen_stop(old_orca, lease, accounts, now()) if old_orca is not None else None
    if stopped == SIGN_IN_REQUIRED:
        accounts.record_sign_in_hold(account_key(old), now=now())
        if account_key(seat) == account_key(old):
            raise SignInRefused(SIGN_IN_REQUIRED)
    elif stopped == UNREACHABLE:
        if account_key(seat) == account_key(old):
            raise RuntimeError("the chosen account is unreachable; the retry picks another")
    elif stopped:
        for account in accounts.list_accounts():
            if (account.key.host, account.key.agent, account.key.account) == (
                    old.host, old.route.split("/")[0], old.account):
                hold_for_quota(accounts, account.key, resets_at=now() + QUOTA_HOLD)
                if (seat.host, seat.account, seat.route.split("/")[0]) == (
                        account.key.host, account.key.account, account.key.agent):
                    raise RuntimeError("the chosen account just reached its limit; the retry picks another")
    request = request_key(project, action, lease=lease)
    session = start_worker(orca, accounts, project, info, seat, action, request,
                           run=run, machine=machine, tracking_url=tracking_url)
    with open_project(project.database, accounts=machine["accounts"]) as store:
        transferred = store.restart_session(lease, session, managed=session.route.startswith(MANAGED_LEASE_ROUTES))
        already_accepted = not transferred and any(
            row.issue == lease.issue and row.role == lease.role and row.session == session for row in store.list_leases()
        )
    if not transferred and not already_accepted:
        stop_reserved_worker(orca, accounts, request, session.dispatch, session.terminal)
        raise RuntimeError("the lease changed before the restart could finish")
    if old_orca is not None and old.dispatch != session.dispatch:
        try:
            old_orca.stop_worker(old.dispatch, terminal=old.terminal)
        except OrcaError:
            pass
    return session


def screen_stop(orca, lease, accounts, at):
    try:
        screen = "\n".join(orca.read_tail(lease.session.terminal, lines=LIMIT_LINES))
    except Exception:
        return None
    if line := unreachable_line(screen):
        occurrence = (f"unreachable_screen:{lease.session.dispatch}", hashlib.sha256(line.encode()).hexdigest())
        return UNREACHABLE if accounts.record_unreachable(account_key(lease.session), at=at, occurrence=occurrence) \
            else None
    if sign_in_refused(screen, screen=True):
        return SIGN_IN_REQUIRED
    return "usage-limit stop on the session" if LIMIT_SCREEN.search(screen) else None


def account_key(session):
    return AccountKey(session.host, session.route.split("/")[0], session.account)


def switch_reason(orca, store, lease, account, now, *, dead):
    reason = account and account_limit(account, lease.session.route, now)
    stopped = screen_stop(orca, lease, store, now) if not reason and not dead else None
    if stopped == SIGN_IN_REQUIRED:
        store.record_sign_in_hold(account_key(lease.session), now=now)
        return stopped
    if stopped == UNREACHABLE:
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
