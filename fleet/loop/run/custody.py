from functools import partial
from pathlib import Path
from time import time

from fleet.config.project import ConfigError
from fleet.loop.decide import held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.loop.run.start_receipts import read_record
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.custody import host_lock
from fleet.orca.failure import TERMINAL_GONE, settled_worker_start
from fleet.orca.harness import matches_worker, observed_exit
from fleet.orca.launch import Replay, absent, launched, replay_worker, stopped
from fleet.orca.profile import claude_account
from fleet.orca.worker_environment import lease_environment, publish_environment, read_published
from fleet.store import LeaseSession, StoreError, custody, events, open_project, seats
from fleet.store.accounts import AccountsStoreError
from fleet.store.conflicts import BASE_CONFLICT
from fleet.store.submissions import submission_lock

GONE = {"dispatch_not_found", "dispatch_inactive"}
LAUNCH_HOLD_SECONDS = 15 * 60


def quiet_hosts(loop, now):
    from fleet.loop.run.metadata import configuration
    hosts = set()
    for project in loop.projects:
        try:
            resources = configuration(project).get("custody", {})
            brief = {name: entry["host"] for name, entry in resources.items() if entry.get("quiet_start") is True}
            release = {name: entry for name, entry in resources.items() if entry.get("quiet_start") == "release"}
            if brief or release:
                with open_project(project.database, accounts=loop.machine["accounts"]) as store:
                    hosts.update(brief[name] for name in custody.unstarted(store, now - 20 * 60) if name in brief)
                    hosts.update(entry["host"] for row in custody.holds(store)
                                 if (entry := release.get(row["resource"])) and now < row["since"] + custody.budget_minutes(entry) * 60)
        except (ConfigError, OSError, StoreError) as error:
            loop.log(f"fleet loop: {project.repository}: could not read quiet-start grants: {error}")
    return hosts


def worker_request(accounts, request):
    return seats.issued_request(request, accounts.check_state(seats.refusal_kind(request))["result"])


def worker_start_key(issued):
    return f"worker_start:{retry_id(issued)}"


def restart_request_key(accounts, project, action, lease):
    legacy = f"fleet:{project.repository}#{action.issue}:{action.role}:{lease.started_at!r}:{action.attempt}"
    if (accounts.check_state(worker_start_key(legacy))["result"] is not None
            or accounts.check_state(seats.refusal_kind(legacy))["result"] is not None):
        return legacy
    return f"{legacy}:after:{lease.session.dispatch}"


def saved_intent(accounts, request):
    return accounts.check_state(worker_start_key(worker_request(accounts, request)))["result"]


def track_launch_hold(loop, kind, request, hold, tier):
    if kind != "unresolved":
        loop.launch_holds.pop(hold, None)
        return
    saved = saved_intent(loop.accounts, request)
    since = saved.get("checked_at") if saved else None
    if since is not None and loop.clock() - since >= LAUNCH_HOLD_SECONDS:
        loop.launch_holds[hold] = {
            "repository": hold[0], "issue": hold[1], "tier": tier, "condition": "launch-hold",
            "at": since + LAUNCH_HOLD_SECONDS,
            "reason": f"the conflict coder launch is unresolved after {LAUNCH_HOLD_SECONDS // 60} minutes"}


def prune_launch_holds(loop, repository, states, tickets, leases):
    leased = {lease.issue for lease in leases}
    for hold in [hold for hold in loop.launch_holds if hold[0] == repository]:
        state, ticket = states.get(hold[1]), tickets.get(hold[1])
        live = (state is not None and state.state == "ci_failed" and state.blocked == BASE_CONFLICT
                and hold[1] not in leased and ticket is not None and ticket.open
                and not held_or_nonwork(ticket) and not ticket.open_blockers)
        if hold[2:] == ("reviewer",):
            live = state and state.state == "reviewing" and ticket and ticket.open
        if not live:
            loop.launch_holds.pop(hold, None)


def recover_start(orca, accounts, request, issued, saved, worktree, title, *, quiet):
    retire = partial(note_worker_refusal, accounts, request, issued)
    if saved.get("operation") and accounts.reservations(seats.replacements, worker_start_key(issued)):
        return Replay("uncertain")
    if saved.get("operation") and not quiet and worktree:
        agent, model, effort = saved["route"].split("/")
        return replay_worker(
            orca, retire, worktree=worktree, accounts=accounts, agent=agent, model=model, effort=None if effort == "-" else effort,
            account=saved["orca_account"], run=saved["run"], brief=saved["brief"], title=f"{title} · {model}",
            request=issued, goal_first=True, operation=saved["operation"], launch_host=saved.get("execution_host"))
    kind, found = read_record(orca, issued, saved)
    return replay_worker(orca, retire, worktree=worktree, receipt=found, unissued=kind == "unissued")


def conflict_launch(loop, project, state, request):
    issued = worker_request(loop.accounts, request)
    saved = loop.accounts.check_state(worker_start_key(issued))["result"]
    if saved and saved.get("prepare_base") is True:
        return "unissued", None
    host = saved["host"] if saved else state.host
    orca = loop.orcas[host]
    kind, found = read_record(orca, issued, saved)
    if kind == "accepted" and saved:
        result = replay_worker(orca, partial(note_worker_refusal, loop.accounts, request, issued),
                               worktree=state.worktree, receipt=found)
        if result.status == "live":
            return recovered_session(loop, project, state, orca, request, issued, saved, result.worker)
        return ("clear" if result.status == "gone" else "unresolved"), None
    if kind == "unissued" and saved:
        return "unissued", None
    if saved or kind == "unresolved":
        return "unresolved", None
    return "clear", None


def note_brief(accounts, terminal, dispatch, *, sent):
    kind = f"worker_brief:{terminal}"
    prior = accounts.check_state(kind)["result"] or {}
    checked_at = max(time(), float(prior.get("checked_at") or 0) + 0.001)
    accounts.record_check(kind, {"checked_at": checked_at, "dispatch": dispatch, "sent": sent})


def recovered_session(loop, project, state, orca, request, issued, saved, found):
    from fleet.loop.run.actions import MANAGED_LEASE_ROUTES
    from fleet.loop.run.briefs import round_brief
    from fleet.loop.run.followups import carries_authority
    from fleet.loop.run.conflicts import brief_outstanding, holds_dispatch, receipt_account
    from fleet.loop.run.inputs import TrackingError, read_ticket

    worktree = state.worktree or saved.get("created_worktree")
    loop.accounts.reservations(seats.note_dispatch, worker_start_key(issued), found["dispatch"],
                               terminal=found["terminal"], host=saved["host"], worktree=worktree, pane=found.get("pane"),
                               execution_host=found.get("execution_host") or saved.get("execution_host"))
    ran_on = recovered_account(orca, saved["route"].split("/")[0], saved["orca_account"], found)
    account = receipt_account(saved["orca_account"], ran_on, saved["account"])
    if account is None:
        if not ran_on:
            return "unresolved", None
        reject_account(orca, loop.accounts, request, found, saved, ran_on)
        return "clear", None
    session = LeaseSession(found["dispatch"], found["terminal"], saved["host"], account, saved["route"], saved["tier"])
    remote = session.host != loop.local_host
    if remote and not worktree:
        return "unresolved", None
    try:
        binding = read_published(orca, loop.accounts, session.terminal, remote=remote,
                                 key=worker_start_key(issued), dispatch=session.dispatch)
        held = holds_dispatch(binding, session.dispatch)
    except (OrcaError, OSError, ValueError, AccountsStoreError):
        return "unresolved", None
    outstanding = brief_outstanding(loop.accounts.check_state(f"worker_brief:{session.terminal}")["result"],
                                    session.dispatch)
    try:
        _, info = read_ticket(decision_issue(loop.tracking, project.repository, state.issue), loop.machine["tiers"])
        saved_brief = saved.get("brief") if carries_authority(project, info, saved.get("brief")) else None
        if not held or outstanding or not (saved_brief or carries_authority(project, info, None)):
            brief = saved_brief or round_brief(orca, project, info, state, remote=remote)
            note_brief(loop.accounts, session.terminal, session.dispatch, sent=False)
            if not held:
                values = lease_environment(project.repository, state.issue, "coder", project.database,
                                           remote_worktree=worktree if remote else None, tracking_url=loop.tracking.url if remote else None)
                publish_environment(orca, loop.accounts, session, values, run=saved.get("run") if launched(session.dispatch) else None)
            orca.send_text(session.terminal, brief)
            note_brief(loop.accounts, session.terminal, session.dispatch, sent=True)
    except (OrcaError, OSError, ValueError, StoreError, AccountsStoreError, TrackingError):
        return "unresolved", None
    with open_project(project.database, accounts=loop.machine["accounts"]) as store:
        owned = store.open_round_lease(state, session, base=saved.get("base"),
                                        managed=session.route.startswith(MANAGED_LEASE_ROUTES))
    if not owned:
        stop_reserved_worker(orca, loop.accounts, request, session.dispatch, session.terminal)
        return "accepted", None
    return "accepted", session


def recovered_account(orca, agent, expected, found):
    try:
        if expected == "system" and not found["account"] and agent not in orca.call("account", "list"):
            return "system"
        if agent == "claude":
            return claude_account(orca, found["terminal"])
        return found["account"]
    except (OrcaError, OSError):
        return None


def note_launch_host(accounts, key, host):
    prior = accounts.check_state(key)["result"]
    accounts.record_check(key, prior | {"execution_host": host, "checked_at": max(time(), prior["checked_at"]) + 1})


def note_worker_refusal(accounts, request, issued, **proof):
    return accounts.retire_start(request, issued, worker_start_key(issued), time(), **proof)


def verify_replacement(database, dispatch, accounts, request, issued, *, fresh, submission=None):
    if not fresh and accounts.reservations(seats.uncertain, worker_start_key(issued)):
        raise OrcaError("unconfirmed replacement held for release")
    with open_project(database) as store, store.question_admission():
        if store.replacement_request(dispatch) == request:
            if submission is not None:
                submission.enter_context(submission_lock(database, dispatch))
            return
    if fresh:
        note_worker_refusal(accounts, request, issued)
    raise OrcaError("replacement lost question custody before launch")


def replacement_lock(database, issue, role, *, blocking=True):
    return host_lock(f"replacement-{retry_id(f'{Path(database).resolve()}:{issue}:{role}')}", blocking=blocking)


def recover_idle_replacement(orca, accounts, database, lease):
    try:
        with replacement_lock(database, lease.issue, lease.role, blocking=False):
            recover_replacement(orca, accounts, database, lease)
    except BlockingIOError:
        pass


def uncertain_replacements(store, accounts, leases):
    for lease in leases:
        request = store.replacement_request(lease.session.dispatch)
        if request is None:
            continue
        issued, host, intent = request, lease.session.host, None
        try:
            issued = worker_request(accounts, request)
            intent = accounts.check_state(worker_start_key(issued))["result"] or {}
        except AccountsStoreError:
            reason = "replacement accounts lookup failed"
        else:
            if not intent or accounts.reservations(seats.uncertain, worker_start_key(issued)):
                continue
            host = intent.get("host") or host
            reason = ("goal-first terminal and pane exit unconfirmed" if intent.get("operation")
                      else "replacement dispatch exit unconfirmed")
        yield {"repository": lease.repository, "issue": lease.issue, "role": lease.role, "request": issued,
               "host": host, "operation": (intent or {}).get("operation"), "reason": reason}


def recover_replacement(orca, accounts, database, lease, *, orcas=None):
    old = lease.session
    with open_project(database) as store:
        request = store.replacement_request(old.dispatch)
        if request is None:
            return
        issued = worker_request(accounts, request)
        key = worker_start_key(issued)
        intent = accounts.check_state(key)["result"]
        if intent is None:
            store.cancel_replacement(request)
            return
        if intent.get("prepare_base") is True:
            if intent.get("operation"):
                return
            known = accounts.reservations(seats.custody, old.dispatch) | {"terminal": old.terminal}
            if gone(orca, old.dispatch, known) and note_worker_refusal(accounts, request, issued):
                store.cancel_replacement(request)
            return
        host = intent.get("host")
        target = orca if host == old.host else (orcas or {}).get(host)
        worker = accounts.reservations(seats.replacement_worker, key)
        if worker:
            if worker["host"] != host:
                return
            dispatch = worker["dispatch"]
            if worker["exited_at"] is None and (target is None or not gone(target, dispatch, worker)):
                return
        else:
            if target is None or intent.get("operation"):
                return
            kind, found = read_record(target, issued, intent)
            if kind != "accepted" or not gone(target, found["dispatch"], found):
                return
            dispatch = None
        if note_worker_refusal(accounts, request, issued, dispatch=dispatch):
            store.cancel_replacement(request)


def retire_restart_collision(orca, accounts, request, issued, *, fresh):
    try:
        if not fresh and not settled_worker_start(orca, retry_id(issued)):
            return False
    except (OrcaError, OSError):
        return False
    return note_worker_refusal(accounts, request, issued)


def exited(orca, dispatch, terminal, *, terminal_gone=False):
    try:
        info = orca.worker_state(dispatch, terminal=terminal)
    except OrcaError as error:
        if terminal_gone or error.code in GONE:
            return error.code in GONE
        raise
    if not matches_worker(info, dispatch, terminal, allow_missing=terminal_gone and launched(dispatch)):
        return False
    return observed_exit(info) and (not terminal_gone or (info.get("worker") or {}).get("state") in (None, "stopped", "lost"))


def stop_confirmed(orca, accounts, dispatch, terminal, *, owner="recorded", host=None, handoff=None, on_stale=None, gone_coder=None):
    from fleet.loop.run.blocked import resolve_close, resume_blocked
    from fleet.loop.run.ownership import guarded_close
    known = (accounts.reservations(seats.handoff_worker, *handoff) if handoff else
             accounts.reservations(seats.stop_evidence, dispatch, host, terminal))
    if host and accounts.reservations(seats.verified_exit, dispatch, host, terminal):
        return True
    if host and owner in (None, "recorded") and not on_stale:
        if known and gone_coder and (gone := gone_coder(orca, dispatch, terminal)) is not None:
            return gone and accounts.reservations(seats.confirm_replacement, known["request"], dispatch, host, terminal, time())
        return bool(known) and resume_blocked(orca, accounts, known, host, terminal)
    if known.get("uncertain"):
        return resolve_close(orca, accounts, known)
    try:
        if launched(dispatch):
            proven = bool(known.get("worktree") and known.get("pane")) and stopped(
                orca, known["worktree"], terminal, known.get("pane"), known.get("execution_host"),
                accounts=accounts, dispatch=dispatch, owner=owner)
        else:
            try:
                guarded_close(orca, terminal, dispatch=dispatch, accounts=accounts, action="stop", owner=owner)
            except OrcaError as error:
                if error.code not in GONE:
                    raise
            proven = exited(orca, dispatch, terminal)
    except OrcaError as error:
        return on_stale() if on_stale and error.code in TERMINAL_GONE else False
    if proven:
        accounts.reservations(seats.record_exit, dispatch, time(), host=host or known.get("host"), terminal=terminal)
    return proven


def stop_reserved_worker(orca, accounts, request, dispatch, terminal):
    if not stop_confirmed(orca, accounts, dispatch, terminal, owner=None):
        return False
    note_worker_refusal(accounts, request, worker_request(accounts, request), dispatch=dispatch)
    return True


def reject_account(orca, accounts, request, worker, intent, ran_on, replacement=None):
    dispatch = worker["dispatch"]
    if replacement is None:
        stopped = stop_reserved_worker(orca, accounts, request, dispatch, worker["terminal"])
    else:
        from fleet.loop.run.ownership import retire_orphan
        configured, issued = replacement
        stopped = retire_orphan(orca, accounts, configured, worker_start_key(issued), misrouted=worker) == dispatch
        stopped = stopped and note_worker_refusal(accounts, request, issued, dispatch=dispatch)
    if not stopped:
        raise OrcaError(f"Orca has not confirmed the misrouted worker {dispatch} stopped; its seat stays held")
    accounts.record_check(f"account_mismatch:{dispatch}", intent | {"ran_on": ran_on, "checked_at": time()})


def gone(orca, dispatch, known):
    try:
        if launched(dispatch):
            return bool(known.get("worktree")) and absent(
                orca, known["worktree"], known.get("terminal"), known.get("pane"), known.get("execution_host"))
        return exited(orca, dispatch, known.get("terminal"))
    except OrcaError:
        return False


def reconcile(orcas, accounts, configured, down=()):
    from fleet.loop.run.ownership import settle_displaced

    databases = accounts.reservations(seats.served)
    proven = accounts.reservations(seats.exits)
    settled = settle_displaced(orcas, accounts, configured, databases, proven, down)
    proven.update(settled)
    for database in databases:
        try:
            watch_exits(orcas, accounts, database, proven, down)
        except StoreError:
            continue
    return settled


def watch_exits(orcas, accounts, database, proven, down):
    now = time()
    confirmed = False
    for known in events.watched(database):
        dispatch, host = known["dispatch"], known["host"]
        terminal = known["terminal"]
        reservation = accounts.reservations(seats.custody, dispatch)
        proved = dispatch in proven and accounts.reservations(seats.verified_exit, dispatch, host, terminal)
        if proved or (host in orcas and host not in down and gone(orcas[host], dispatch, reservation | known)):
            confirmed |= events.confirm_exit(database, dispatch, now, terminal=terminal, host=host)
    events.forget_confirmed_exits(database)
    if confirmed:
        accounts.request_check("loop", follow_up=True)
