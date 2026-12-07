import hashlib
import json
import re
from dataclasses import dataclass, replace
from functools import partial
from math import inf, nextafter
from pathlib import Path
from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE, account_limit, account_route, seat_blocker, zero_sessions
from fleet.accounts.usage import hold_for_screen_quota, launch_evidence, sign_in_refused, unreachable_lines
from fleet.accounts.usage.sources import network_kind
from fleet.config.machine import orca_account
from fleet.github.checkout import git
from fleet.github.client import GitHubError, gh
from fleet.loop.run.binding import coordinator
from fleet.loop.run.briefs import goal_first_brief, progress_path, worker_brief
from fleet.loop.run.custody import (fence, note_worker_refusal, restart_request_key, retire_restart_collision,
                                    saved_intent, stop_confirmed, stop_reserved_worker, worker_request, worker_start_key)
from fleet.orca.adapter import OrcaError
from fleet.orca.launch import launch_operation, launched
from fleet.orca.worker_environment import lease_environment, publish_environment
from fleet.store import LeaseExists, LeaseSession, StoreError, open_project, read_seat_occupancy, record_session_base, seats
from fleet.store.accounts import SIGN_IN_REQUIRED, UNREACHABLE, AccountKey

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
    same_model_fallback: bool = False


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


def request_key(project, action, *, claim):
    return f"fleet:{project.repository}#{action.issue}:{action.role}:claim-{claim}"


def saved_seat(accounts, request):
    saved = saved_intent(accounts, request)
    return saved and Seat(saved["host"], saved["account"], saved["route"], saved["tier"],
                          same_model_fallback=saved.get("same_model_fallback", False))


def off_loop_host(host, agent, machine):
    return agent in machine.get("goal_first", ()) and host != machine["accounts"].get("local_host", "local")


def launch_worker(orca, accounts, machine, seat, **launch):
    session, _ = launch_with_base(orca, accounts, machine, seat, **launch)
    return session


def launch_with_base(orca, accounts, machine, seat, *, run, worktree, brief, title, request, excluded_models=(),
                     environment=None, prepare=None, occupant=None, restart=False):
    if occupant is None and environment and environment.get("FLEET_DB"):
        occupant = (environment["FLEET_DB"], int(environment["FLEET_ISSUE"]), environment["FLEET_ROLE"])
    if occupant:
        occupant = (str(Path(occupant[0]).resolve()), *occupant[1:])
    if current := getattr(orca, "coordinator", None):
        orca.coordinator = coordinator(accounts) or current
    for attempt in range(2):
        session, seat, base = launch_attempt(orca, accounts, machine, seat, run=run, worktree=worktree, brief=brief,
                                             title=title, request=request, attempt=attempt,
                                             excluded_models=excluded_models, prepare=prepare, occupant=occupant,
                                             restart=restart)
        if session is not None:
            if environment is not None:
                publish_environment(orca, accounts, session, environment, run=run if launched(session.dispatch) else None)
            return session, base
    failure = OrcaError("Fleet could not verify the leased account for either worker. Both workers were stopped.")
    failure.refused = True
    raise failure


def launch_attempt(orca, accounts, machine, seat, *, run, worktree, brief, title, request, attempt, excluded_models,
                   prepare=None, occupant=None, restart=False):
    issued = worker_request(accounts, request)
    key = worker_start_key(issued)
    saved = accounts.check_state(key)["result"]
    if saved:
        if (saved["run"], saved["host"]) != (run, seat.host):
            raise OrcaError("this worker request belongs to a different Run or host")
        seat = Seat(saved["host"], saved["account"], saved["route"], saved["tier"],
                    same_model_fallback=saved.get("same_model_fallback", False))
        account = saved["orca_account"]
    else:
        seat = replace(seat, route=account_route(seat.route, machine["limits"].get(seat.account, {})))
        account = orca_account(machine, seat.account)
    agent, model, effort = seat.route.split("/")
    if model in excluded_models and not seat.same_model_fallback:
        raise OrcaError(f"reserved worker route {seat.route} uses a model that held the coder lease")
    if seat.same_model_fallback:
        if model not in excluded_models:
            raise OrcaError(f"reserved worker route {seat.route} no longer matches the head author's model")
        brief += "\nSame-model fallback (same_model_fallback): this reviewer uses the head author's model."
    if saved:
        goal_first, operation, prompt = "operation" in saved, saved.get("operation"), saved.get("brief", brief)
    else:
        goal_first = agent in machine.get("goal_first", ())
        if goal_first and off_loop_host(seat.host, agent, machine):
            raise OrcaError(f"{agent} starts with /goal only on the loop host, not on {seat.host}")
        operation = launch_operation(issued, int(time() * 1000)) if goal_first else None
        prompt = goal_first_brief(brief) if goal_first else brief
    intent = {"run": run, "host": seat.host, "account": seat.account, "route": seat.route, "tier": seat.tier,
              "orca_account": account, **({"operation": operation, "brief": prompt} if goal_first else {})}
    if seat.same_model_fallback:
        intent["same_model_fallback"] = True

    reserved_here, fresh, base = False, False, None

    def reserve():
        nonlocal reserved_here, fresh, base
        now = time()
        record = intent | {"checked_at": now, "prepare_base": prepare is not None}
        try:
            prior, held = accounts.admit(
                key, record, account_key(seat), seat.route, now=now, base=request, issued=issued, slot=occupant,
                occupancy=partial(read_seat_occupancy, occupant, now, machine["accounts"], LEASE_DEAD_AGE),
                decide=lambda usage, occupied: seat_blocker(usage, seat.route, occupied, machine["limits"], now),
            )
        except StoreError as error:
            raise OrcaError(str(error)) from error
        if held:
            refusal = {seats.RETIRED: OrcaError, SIGN_IN_REQUIRED: SignInRefused}.get(held, AccountHeld)
            raise refusal(held)
        if prior is not None and {name: value for name, value in prior.items()
                                  if name not in ("checked_at", "execution_host", "base", "prepare_base")} != intent:
            raise OrcaError("this worker request already reserved a different seat or way of starting; retry it")
        record = prior or record
        reserved_here, base = True, record.get("base")
        if record.get("prepare_base"):
            base = prepare() if prepare else None
            accounts.record_check(key, record | {"base": base, "prepare_base": False,
                                                 "checked_at": max(time(), nextafter(record["checked_at"], inf))})
        fresh = prior is None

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
        if restart and error.code == "request_mismatch":
            error.refused = retire_restart_collision(orca, accounts, request, issued, fresh=fresh)
            if error.refused and not attempt:
                return None, seat, None
        elif error.refused:
            error.refused = note_worker_refusal(accounts, request, issued, unissued=not reserved_here)
        if (found := not isinstance(error, AccountHeld) and launch_evidence(error)) and found[0] == "sign-in":
            accounts.record_sign_in_hold(account_key(seat), at=found[1], until=time() + SIGN_IN_COOLDOWN)
        elif found:
            accounts.record_unreachable(account_key(seat), at=found[1], kind=found[0])
        raise
    if worker_request(accounts, request) != issued:
        raise OrcaError(seats.RETIRED)
    accounts.reservations(seats.note_dispatch, key, started["dispatch"], terminal=started["terminal"], host=seat.host,
                          worktree=str(worktree), pane=started.get("pane"),
                          execution_host=started.get("execution_host") or (saved or {}).get("execution_host"))
    if (ran_on := started["account"]) == account:
        return LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route,
                            seat.tier), seat, base
    if not stop_reserved_worker(orca, accounts, request, started["dispatch"], started["terminal"]):
        raise OrcaError(f"Orca has not confirmed the misrouted worker {started['dispatch']} stopped; its seat stays held")
    accounts.record_check(f"account_mismatch:{started['dispatch']}", intent | {"ran_on": ran_on, "checked_at": time()})
    return None, seat, None


def start_worker(orca, accounts, project, info, seat, action, key, *, run, machine, tracking_url=None,
                 answers=(), fenced=lambda: True, round_state=None):
    path = round_state.worktree if round_state else orca.ensure_worktree(
        repo=project.hosts[seat.host], branch=info.branch, base=project.base_branch)
    remote = seat.host != machine["accounts"].get("local_host", "local")
    brief = worker_brief(project, info, restarted=action.kind == "restart" or round_state is not None,
                         answers=answers, remote_worktree=path if remote else None,
                         round_head=round_state.head_sha if round_state else None)
    if round_state and round_state.notes:
        progress = progress_path(path if remote else project.root, info.issue)
        if remote:
            code, contents = orca.terminal_output(["cat", "--", str(progress)], timeout=15)
            if code:
                raise OrcaError("The remote worker's progress.md could not be read")
        else:
            contents = progress.read_text(encoding="utf-8")
        brief += f"\n\nProgress from the previous round:\n{contents}\n\nTask CI failed on {round_state.head_sha}.\n"
        brief += round_state.notes
    return launch_with_base(
        orca, accounts, machine, seat, run=run, worktree=path,
        brief=brief,
        title=f"#{info.issue} coder", request=key, occupant=(str(Path(project.database).absolute()), info.issue, "coder"),
        environment=lease_environment(project.repository, info.issue, "coder", project.database,
                                      remote_worktree=path if remote else None, tracking_url=tracking_url),
        prepare=(lambda: worktree_head(orca, path) if fenced() else None) if action.role == "coder" else None,
        restart=action.kind == "restart")


def start(tracking, orca, accounts, project, info, seat, action, *, run, machine):
    tracking.write_card(project.repository, action.issue, "agent", claim_text(seat))
    tracking.write_card(project.repository, action.issue, "stage", "Coding")
    remote = seat.host != machine["accounts"].get("local_host", "local")
    request = request_key(project, action, claim=seat.claim)
    try:
        session, base = start_worker(orca, accounts, project, info, seat, action, request,
                                     run=run, machine=machine, tracking_url=tracking.url if remote else None)
    except OrcaError as error:
        if error.refused or isinstance(error, AccountHeld):
            tracking.write_card(project.repository, action.issue, "agent", None)
        raise
    with open_project(project.database, accounts=machine["accounts"]) as store:
        try:
            store.open_lease(action.issue, "coder", repository=project.repository, stage="Coding",
                             session=session, managed=session.route.startswith(MANAGED_LEASE_ROUTES), log="started")
        except LeaseExists:
            lost = not any((row.issue, row.role, row.session.dispatch) == (action.issue, "coder", session.dispatch)
                           for row in store.list_leases())
        else:
            lost = False
        if not lost:
            record_session_base(store, action.issue, session.dispatch, base)
    if lost:
        stop_reserved_worker(orca, accounts, request, session.dispatch, session.terminal)
        raise RuntimeError("another start holds this ticket's lease; its worker was stopped or stays reserved")
    write_lease_card(tracking, project, action.issue, session.route)


def seat_full(error):
    return "no free sessions" in str(error)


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


def restart(orca, old_orca, accounts, project, info, seat, action, lease, *, run, machine, now=time, tracking_url=None,
            log="restarted"):
    old = lease.session
    stopped = screen_stop(old_orca, lease, accounts, now) if old_orca is not None else None
    if stopped == SIGN_IN_REQUIRED:
        if account_key(seat) == account_key(old):
            raise SignInRefused(SIGN_IN_REQUIRED)
    elif stopped == UNREACHABLE:
        if account_key(seat) == account_key(old):
            raise AccountHeld("the chosen account is unreachable; the retry picks another")
    elif stopped and account_key(seat) == account_key(old):
        raise AccountHeld("the chosen account just reached its limit; the retry picks another")
    request = restart_request_key(accounts, project, action, lease)
    with open_project(project.database, accounts=machine["accounts"]) as store:
        answers = [answer for _, answer in store.freeze_brief(lease, request)]
        round_state = store.ticket_round(project.repository, action.issue) if action.role == "coder" else None
        if round_state and (round_state.state != "coding" or round_state.host != seat.host
                            or round_state.branch != info.branch):
            round_state = None
    launch = partial(start_worker, orca, accounts, project, info, seat, action, request, run=run, machine=machine,
                     tracking_url=tracking_url, answers=answers, round_state=round_state)
    try:
        session, base = launch(fenced=lambda: old.host == seat.host and fence(old_orca, accounts, old))
        stopped_first = False
    except AccountHeld as error:
        stopped_first = account_key(seat) == account_key(old) and seat_full(error) and fence(old_orca, accounts, old)
        if not stopped_first:
            raise
        session, base = launch(fenced=lambda: old.host == seat.host)
    with open_project(project.database, accounts=machine["accounts"]) as store:
        store.bind_launch(request, session.dispatch)
        transferred = store.restart_session(lease, session, managed=session.route.startswith(MANAGED_LEASE_ROUTES),
                                            log=log)
        already_accepted = not transferred and any((row.issue, row.role, row.session) == (lease.issue, lease.role, session)
                                                   for row in store.list_leases())
    if not transferred and not already_accepted:
        stop_reserved_worker(orca, accounts, request, session.dispatch, session.terminal)
        raise RuntimeError("the lease changed before the restart could finish")
    with open_project(project.database, accounts=machine["accounts"]) as store:
        record_session_base(store, lease.issue, session.dispatch, base)
    if old_orca is not None and old.dispatch != session.dispatch and not stopped_first:
        stop_confirmed(old_orca, accounts, old.dispatch, old.terminal)
    return session


def screen_stop(orca, lease, accounts, clock):
    try:
        tail = orca.read_tail(lease.session.terminal, lines=LIMIT_LINES)
    except Exception:
        return None
    at = clock()
    lines = unreachable_lines(screen := "\n".join(tail))
    digests = {hashlib.sha256(line.encode()).hexdigest() for line in lines}
    kind = next((kind for line in reversed(lines) if (kind := network_kind(line))), UNREACHABLE)
    if accounts.record_unreachable(account_key(lease.session), at=at, kind=kind,
                                   screen=(f"unreachable_screen:{lease.session.dispatch}", digests)):
        return UNREACHABLE
    if lines:
        return None
    if sign_in_refused(screen, screen=True):
        return SIGN_IN_REQUIRED if accounts.record_sign_in_hold(account_key(lease.session), at=at) else None
    if hold_for_screen_quota(accounts, account_key(lease.session), orca, lease.session, tail,
                             seen_at=at, duration=QUOTA_HOLD):
        return "usage-limit stop on the session"
    return None


def account_key(session):
    return AccountKey(session.host, session.route.split("/")[0], session.account)


def switch_reason(orca, store, lease, account, now, *, dead, clock=time):
    reason = account and account_limit(account, lease.session.route, now)
    stopped = screen_stop(orca, lease, store, clock) if not reason and not dead else None
    if stopped == SIGN_IN_REQUIRED:
        return stopped
    if stopped == UNREACHABLE:
        return stopped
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
