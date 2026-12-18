import json
import logging
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from math import inf, nextafter
from pathlib import Path
from time import time

from fleet.accounts.pick import LEASE_DEAD_AGE, account_route, pick_seat, seat_blocker
from fleet.accounts.usage import configured_usage, launch_evidence
from fleet.config.machine import orca_account
from fleet.github.checkout import GitTimeout, git
from fleet.github.client import GitHubError, gh
from fleet.loop.run.binding import coordinator
from fleet.loop.run.board import IN_FLIGHT
from fleet.loop.run.briefs import launch_prompt, round_brief, worker_brief
from fleet.loop.run.custody import (note_brief, note_launch_host, note_worker_refusal, quiet_hosts, reject_account,
                                    replacement_lock, retire_restart_collision, saved_intent, stop_reserved_worker,
                                    verify_replacement, worker_request, worker_start_key)
from fleet.loop.run.harness import MANAGED_LEASE_ROUTES, account_key, switch_reason as switch_reason
from fleet.loop.run.followups import carries_authority
from fleet.loop.run.execution import check_start
from fleet.loop.run.inputs import TrackingError, fresh_coder_info
from fleet.loop.run.log import MISSING_BASE, UNVERIFIED_HEAD
from fleet.loop.run.questions import cancel_replacement, reserve_replacement
from fleet.loop.run.seating import (Seat as Seat, claim_text, claimed_seat as claimed_seat, fleet_leases,
                                    off_loop_host, read_claim as read_claim, request_key, saved_seat as saved_seat)
from fleet.orca.adapter import OrcaError
from fleet.orca.launch import launch_operation, launched, replay_worker
from fleet.orca.worker_environment import lease_environment, publish_environment
from fleet.store import LeaseExists, LeaseSession, StoreError, open_project, read_seat_occupancy, seats, ticket_capacity
from fleet.store.accounts import SIGN_IN_REQUIRED
from fleet.store.authors import COMMIT
from fleet.store.events import by_hand

SIGN_IN_COOLDOWN = 30 * 60

class AccountHeld(OrcaError):
    pass

class HostQuiet(RuntimeError):
    pass


def admit_coder_start(loop, host):
    if host in quiet_hosts(loop, loop.clock()):
        raise HostQuiet("host quiet for a custody grant")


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
    landing: dict | None = None
    landing_revision: int | None = None


def launch_worker(orca, accounts, machine, seat, **launch):
    return launch_with_base(orca, accounts, machine, seat, **launch)[0]


def launch_with_base(orca, accounts, machine, seat, *, run, worktree, brief, title, request, excluded_models=(),
                     environment=None, prepare=None, occupant=None, restart=False, replacement_locked=False,
                     workspace=None, before_reserve=None, frozen_dispatch=None, publish_restart=None, authority=None, ticket_limit=None):
    if occupant is None and environment and environment.get("FLEET_DB"):
        occupant = (environment["FLEET_DB"], int(environment["FLEET_ISSUE"]), environment["FLEET_ROLE"])
    if occupant:
        occupant = (str(Path(occupant[0]).resolve()), *occupant[1:])
    lock = replacement_lock(*occupant) if occupant and not replacement_locked else nullcontext()
    with lock:
        try:
            incumbent = reserve_replacement(occupant, request, machine["accounts"], frozen_dispatch)
            if current := getattr(orca, "coordinator", None):
                orca.coordinator = coordinator(accounts) or current
            for attempt in range(2):
                session, seat, base = launch_attempt(orca, accounts, machine, seat, run=run, worktree=worktree, brief=brief,
                                                     title=title, request=request, attempt=attempt, incumbent=incumbent,
                                                     excluded_models=excluded_models, prepare=prepare, occupant=occupant,
                                                     restart=restart, workspace=workspace, before_reserve=before_reserve,
                                                     authority=authority, ticket_limit=ticket_limit)
                if session is not None:
                    if environment is not None:
                        values = environment() if callable(environment) else environment
                        bound_run = run if launched(session.dispatch) else None
                        if publish_restart is not None:
                            publish_restart(session, base, values, bound_run)
                        else:
                            note_brief(accounts, session.terminal, session.dispatch, sent=True)
                            publish_environment(orca, accounts, session, values, run=bound_run)
                    return session, base
            cancel_replacement(occupant and occupant[0], request, machine["accounts"])
            failure = OrcaError("Fleet could not verify the leased account for either worker. Both workers were stopped.")
            failure.refused = True
            raise failure
        except OrcaError as error:
            if workspace and workspace.created and (error.refused or isinstance(error, AccountHeld)):
                orca.remove_unlaunched_worktree(workspace.created)
                with open_project(workspace.database) as store:
                    store.forget_worktree(workspace.issue, workspace.host, workspace.created)
            raise


def launch_attempt(orca, accounts, machine, seat, *, run, worktree, brief, title, request, attempt, incumbent, excluded_models,
                   prepare=None, occupant=None, restart=False, workspace=None, before_reserve=None, authority=None, ticket_limit=None):
    from fleet.loop.run.dispatch import admit_coder_issue, check_saved_launch, count_unproven_pane
    issued = worker_request(accounts, request)
    key = worker_start_key(issued)
    if saved := accounts.check_state(key)["result"]:
        check_saved_launch(accounts, request, issued, saved, run, seat.host, authority)
        seat = Seat(saved["host"], saved["account"], saved["route"], saved["tier"],
                    same_model_fallback=saved.get("same_model_fallback", False), receipt=saved.get("receipt", ()))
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
            raise OrcaError(f"{agent} starts with agent launch only on the loop host, not on {seat.host}")
        operation = launch_operation(issued, int(time() * 1000)) if goal_first else None
        prompt = launch_prompt(agent, brief) if goal_first else brief
    investigation = saved.get("investigation") if saved else authority and not authority(None)
    intent = {"run": run, "host": seat.host, "account": seat.account, "route": seat.route, "tier": seat.tier,
              "orca_account": account, **({"operation": operation, "brief": prompt} if goal_first else {}),
              **({"investigation": True} if investigation else {}),
              **({"same_model_fallback": True} if seat.same_model_fallback else {}),
              **({"receipt": seat.receipt} if seat.receipt else {})}

    admit_issue = partial(admit_coder_issue, before_reserve, orca, accounts, request, issued)
    reserved_here, fresh, base = False, False, None

    def reserve():
        nonlocal reserved_here, fresh, base, worktree
        if before_reserve is not None:
            before_reserve()
        now = time()
        record = intent | {"checked_at": now, "prepare_base": prepare is not None}
        if prepare is None and occupant and occupant[2] == "coder":
            record["base"] = None
        try:
            prior, held = accounts.admit(
                key, record, account_key(seat), seat.route, now=now, base=request, issued=issued, slot=occupant, ticket_limit=ticket_limit,
                replacement=request if incumbent else None, incumbent=incumbent if restart else None,
                occupancy=partial(read_seat_occupancy, occupant, now, machine["accounts"], LEASE_DEAD_AGE),
                decide=lambda usage, occupied: seat_blocker(usage, seat.route, occupied, machine["limits"], now),
            )
        except StoreError as error:
            raise OrcaError(str(error)) from error
        if held:
            if held != seats.RETIRED:
                cancel_replacement(occupant and occupant[0], request, machine["accounts"])
            refusal = {seats.RETIRED: OrcaError, SIGN_IN_REQUIRED: SignInRefused}.get(held, AccountHeld)
            raise refusal(held)
        if prior is not None and {name: value for name, value in prior.items()
                                  if name not in ("checked_at", "execution_host", "base", "prepare_base",
                                                  "created_worktree")} != intent:
            raise OrcaError("this worker request already reserved a different seat or way of starting; retry it")
        if incumbent is not None:
            verify_replacement(occupant[0], incumbent, accounts, request, issued, fresh=prior is None)
        record = prior or record
        reserved_here, base = True, record.get("base")
        if workspace:
            workspace.created = workspace.created or record.get("created_worktree")
            try:
                worktree = workspace.resolve()
            except (OrcaError, OSError) as error:
                if record.get("prepare_base") and not getattr(error, "refused", False):
                    note_worker_refusal(accounts, request, issued)
                raise
        if record.get("prepare_base"):
            base = prepare() if prepare else None
            if not COMMIT.fullmatch(base or ""):
                error = OrcaError(UNVERIFIED_HEAD)
                error.refused = True
                raise error
            if workspace and workspace.created:
                record = record | {"created_worktree": workspace.created}
            accounts.record_check(key, record | {"base": base, "prepare_base": False,
                                                 "checked_at": max(time(), nextafter(record["checked_at"], inf))})
        elif prepare and not COMMIT.fullmatch(base or ""):
            raise OrcaError(MISSING_BASE)
        fresh = prior is None
        prepared = (worktree, prompt(worktree) if callable(prompt) else prompt) if workspace else None
        check_launch(safe_to_retire=bool(record.get("prepare_base")))
        return prepared

    def check_launch(retry=None, *, safe_to_retire=None):
        if before_reserve is not None and prepare is not None:
            admit_issue(safe_to_retire=fresh if retry is not None else safe_to_retire, retry=retry)
        if incumbent is not None:
            verify_replacement(occupant[0], incumbent, accounts, request, issued, fresh=fresh,
                               submission=submission if retry is None else None)

    with ExitStack() as submission:
        result = replay_worker(
            orca, partial(note_worker_refusal, accounts, request, issued), accounts=accounts,
            verification=lambda: (not fresh or attempt or (occupant and occupant[2] == "reviewer"), worktree),
            worktree=worktree, agent=agent, model=model, effort=None if effort == "-" else effort,
            account=account, run=run, brief=prompt, title=f"{title} · {model}", request=issued, before_start=reserve,
            reselect=attempt > 0, goal_first=goal_first, operation=operation, before_retry=check_launch,
            launch_host=(saved or {}).get("execution_host"), note_host=partial(note_launch_host, accounts, key),
            hold_replacement=partial(accounts.reservations, seats.flag_replacement, key) if incumbent else None,
        )
    if error := result.error:
        error.fleet_issued = issued
        if workspace and reserved_here and result.terminal_unconfirmed:
            count_unproven_pane(accounts, issued)
        gone = result.status == "gone"
        collision = restart and error.code == "request_mismatch"
        if collision:
            error.refused = retire_restart_collision(orca, accounts, request, issued, fresh=fresh)
        elif error.refused and not gone:
            error.refused = note_worker_refusal(accounts, request, issued, unissued=not reserved_here)
        if error.refused:
            if not attempt and (gone or collision):
                return None, seat, None
            cancel_replacement(occupant and occupant[0], request, machine["accounts"])
        if (found := not isinstance(error, AccountHeld) and launch_evidence(error)) and found[0] == "sign-in":
            accounts.record_sign_in_hold(account_key(seat), at=found[1], until=time() + SIGN_IN_COOLDOWN)
        elif found:
            accounts.record_unreachable(account_key(seat), at=found[1], kind=found[0])
        raise error
    started = result.worker
    accounts.reservations(seats.note_dispatch, key, started["dispatch"], terminal=started["terminal"], host=seat.host,
                          worktree=str(worktree), pane=started.get("pane"),
                          execution_host=started.get("execution_host") or (saved or {}).get("execution_host"))
    if occupant and Path(occupant[0]).is_file():
        with open_project(occupant[0]) as store:
            store.record_owned(occupant[1], "terminal", seat.host, started["terminal"], started["dispatch"])
    if worker_request(accounts, request) != issued:
        raise OrcaError(seats.RETIRED)
    if (ran_on := started["account"]) == account:
        return LeaseSession(started["dispatch"], started["terminal"], seat.host, seat.account, seat.route,
                            seat.tier), seat, base
    reject_account(orca, accounts, request, started, intent, ran_on, (machine["accounts"], issued) if incumbent else None)
    return None, seat, None


def start_worker(orca, accounts, project, info, seat, action, key, *, run, machine, tracking_url=None,
                 answers=(), fenced=None, round_state=None, frozen_dispatch=None, resumed=False,
                 before_reserve=None, publish_restart=None, tracking=None):
    from fleet.loop.run import dispatch, worktree_drift
    ensure = partial(worktree_drift.held_worktree, orca, accounts, project.repository, issue=info.issue,
                     repo=project.hosts[seat.host], branch=info.branch, base=info.checkout_base(project.base_branch))
    workspace = dispatch.NewWorktree(ensure, project.database, info.issue, seat.host, plan=info.plan) if action.kind == "start" else None
    path = worktree_drift.checked_round(orca, accounts, project.repository, info, round_state) if round_state else None if workspace else ensure()
    remote = seat.host != machine["accounts"].get("local_host", "local")
    def describe(worktree):
        return worker_brief(project, info, restarted=resumed or action.kind == "restart" or bool(info.resume_head),
                            answers=answers, orca=orca if remote else None, remote_worktree=worktree if remote else None, worktree=worktree)
    if round_state:
        brief = round_brief(orca, project, info, round_state, remote=remote)
    else:
        brief = describe if remote and workspace else describe(path)

    def prepare():
        if action.kind == "restart":
            fenced()
        try:
            if action.kind == "restart" and orca.worktree_branch(path) != info.branch:
                raise OrcaError(f"cannot verify destination HEAD on {info.branch} after stopping the coder")
            head = worktree_head(orca, workspace.path if workspace else path)
            return head if not workspace or not info.resume_head or head == info.resume_head else None
        except (OSError, OrcaError, GitTimeout) as error:
            if action.kind == "restart" and isinstance(error, OrcaError):
                error.refused = True
                raise
            refusal = OrcaError(UNVERIFIED_HEAD)
            refusal.refused = True
            raise refusal from error

    launch = partial(
        launch_with_base, orca, accounts, machine, run=run, worktree=path, brief=brief,
        title=f"#{info.issue} coder", request=key, occupant=(str(Path(project.database).absolute()), info.issue, "coder"),
        environment=lambda: lease_environment(project.repository, info.issue, "coder", project.database,
                                               remote_worktree=(workspace.path if workspace else path) if remote else None,
                                               tracking_url=tracking_url),
        prepare=prepare if action.role == "coder" else None, restart=action.kind == "restart", workspace=workspace,
        replacement_locked=frozen_dispatch is not None, frozen_dispatch=frozen_dispatch,
        before_reserve=before_reserve, publish_restart=publish_restart,
        ticket_limit=machine.get("project_limits", {}).get(project.repository) if workspace or ticket_capacity.deferred(round_state) else None,
        authority=partial(carries_authority, project, info))
    refused = set()
    while True:
        try:
            return launch(seat)
        except AccountHeld as error:
            if str(error) == "project ticket limit" or action.kind == "restart" or saved_intent(accounts, key):
                raise
            refused.add(seat.account)
            now, limits = time(), machine["limits"]
            route = account_route(seat.route, limits.get(seat.account, {}))
            candidates = [row for row in configured_usage(accounts, machine, now=now)
                          if row.key.account not in refused
                          and account_route(route, limits.get(row.key.account, {})) == route]
            pick = pick_seat(seat.tier, info.kind, "coder", machine["tiers"], candidates,
                             fleet_leases(accounts, project.database), now=now, limits=limits, host=seat.host,
                             override=route, split=machine.get("split"))
            if not pick.account:
                raise
            seat = replace(seat, account=pick.account.account, route=route, receipt=(pick.split, pick.fill))
            if tracking is not None:
                tracking.write_card(project.repository, action.issue, "agent", claim_text(seat))


def admit_start(project, issue, force=False):
    with open_project(project.database) as store:
        state = store.ticket_round(project.repository, issue)
    if state and state.state in IN_FLIGHT and not force:
        raise RuntimeError(f"#{issue}'s round is {state.state}: wait for the loop, or run fleet start {issue} --force")
    return state


def start(tracking, orca, accounts, project, info, seat, action, *, run, machine, force=False, log="started", before_reserve=None):
    previous = admit_start(project, action.issue, force)
    info = fresh_coder_info(tracking, project, info, starting=True)
    check_start(project, info, None)
    before_reserve = partial(check_start, project, info, before_reserve)
    forced = previous and previous.state in IN_FLIGHT
    tracking.write_card(project.repository, action.issue, "agent", claim_text(seat))
    tracking.write_card(project.repository, action.issue, "stage", "Coding")
    request = request_key(project, action, claim=seat.claim)
    try:
        session, base = start_worker(orca, accounts, project, info, seat, action, request,
                                     run=run, machine=machine, tracking_url=tracking.url,
                                     resumed=previous is not None, before_reserve=before_reserve, tracking=tracking)
    except OrcaError as error:
        if error.refused or isinstance(error, AccountHeld):
            tracking.write_card(project.repository, action.issue, "agent", None)
        raise
    with open_project(project.database, accounts=machine["accounts"]) as store:
        try:
            store.open_lease(action.issue, "coder", repository=project.repository, stage="Coding",
                             session=session, base=base, managed=session.route.startswith(MANAGED_LEASE_ROUTES),
                             log=by_hand("started", f"forced over a {previous.state} round") if forced else log)
        except LeaseExists:
            lost = not any((row.issue, row.role, row.session.dispatch) == (action.issue, "coder", session.dispatch)
                           for row in store.list_leases())
        else:
            lost = False
    if lost:
        stop_reserved_worker(orca, accounts, request, session.dispatch, session.terminal)
        raise RuntimeError("another start holds this ticket's lease; its worker was stopped or stays reserved")
    tracking.write_card(project.repository, action.issue, "agent", session.route)
    if info.status != "Active":
        try:
            tracking.write_card(project.repository, action.issue, "status", "Active")
        except TrackingError as error:
            logging.getLogger(__name__).warning("%s#%s started. Board status pending reconciliation: %s",
                                                project.repository, action.issue, error)


def seat_full(error):
    return "no free sessions" in str(error)


def worktree_head(orca, path):
    if getattr(orca, "environment", None) in (None, "local"):
        code, head = git(path, "rev-parse", "--verify", "HEAD^{commit}")
    else:
        code, head = orca.terminal_output(["git", "-C", str(path), "rev-parse", "--verify", "HEAD^{commit}"], orca.timeout)
    head = (head or "").strip()
    return head if code == 0 and COMMIT.fullmatch(head) else None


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
