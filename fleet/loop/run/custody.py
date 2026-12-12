from functools import partial
from pathlib import Path
from time import time

from fleet.config.project import ConfigError, load_project
from fleet.loop.decide import held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.custody import host_lock
from fleet.orca.failure import discovery_retry, opened_terminals, settled_worker_start
from fleet.orca.harness import read_harness
from fleet.orca.launch import absent, launched, replay_worker, stopped
from fleet.orca.profile import claude_account
from fleet.orca.worker_environment import lease_environment, publish_environment, read_published
from fleet.store import LeaseSession, StoreError, custody, displaced_workers, events, open_project, seats
from fleet.store.accounts import AccountsStoreError
from fleet.store.conflicts import BASE_CONFLICT

GONE = {"dispatch_not_found", "dispatch_inactive"}
LAUNCH_HOLD_SECONDS = 15 * 60
QUIET_START_SECONDS = 20 * 60


def quiet_hosts(loop, now):
    hosts = set()
    for project in loop.projects:
        if not (project.root / "fleet.toml").is_file():
            continue
        try:
            resources = load_project(project.root).get("custody", {})
            quiet = {name: entry["host"] for name, entry in resources.items() if entry.get("quiet_start") is True}
            if quiet:
                with open_project(project.database, accounts=loop.machine["accounts"]) as store:
                    hosts.update(quiet[name] for name in custody.unstarted(store, now - QUIET_START_SECONDS)
                                 if name in quiet)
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
        if not live:
            del loop.launch_holds[hold]


def start_status(orca, request):
    command = ("orchestration", "request-show", "--request", str(request), "--full")
    status = orca.call(*command)
    host = getattr(orca, "environment", None)
    if status.get("state") == "absent" and host not in (None, "local"):
        return orca.call(*command, "--on", host)
    return status


def recover_start(orca, accounts, request, issued, saved, worktree, title, *, quiet):
    retire = partial(note_worker_refusal, accounts, request, issued)
    if saved.get("operation") and not quiet and worktree:
        agent, model, effort = saved["route"].split("/")
        return replay_worker(
            orca, retire, worktree=worktree, agent=agent, model=model, effort=None if effort == "-" else effort,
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


def read_record(orca, issued, saved):
    if saved and saved.get("operation"):
        return "unresolved", None
    try:
        request = retry_id(issued)
        status = start_status(orca, request)
        receipt = status.get("receipt") or {}
        if (saved and saved["route"].startswith("codex/")
                and (status.get("state"), status.get("method")) == ("completed", "orchestration.workerStart")
                and (receipt.get("state"), receipt.get("turnStart")) == ("outcome_unknown", "unobserved")):
            kind, found = worker_record(start_status(orca, discovery_retry(request)))
            return (kind, found) if kind == "accepted" else ("unresolved", None)
        return worker_record(status)
    except (OrcaError, OSError):
        return "unresolved", None


def worker_record(status):
    status = status or {}
    receipt = status.get("receipt") or {}
    if (status.get("state"), status.get("method")) == ("completed", "orchestration.workerStart"):
        dispatch = receipt.get("dispatchId")
        state = receipt.get("state") or receipt.get("status")
        terminals = [effect["id"] for effect in receipt.get("effects") or []
                     if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
        if (dispatch and len(terminals) == 1 and state not in {"starting", "outcome_unknown", "failed"}
                and receipt.get("turnStart") != "unobserved"):
            return "accepted", {"dispatch": dispatch, "terminal": terminals[0], "pane": receipt.get("paneKey"),
                                "account": receipt.get("accountId"),
                                "execution_host": receipt.get("executionHostId")}
        if not dispatch and state == "failed" and not opened_terminals(receipt):
            return "unissued", None
        return "unresolved", None
    if status.get("state") == "absent":
        return "absent", None
    return "unresolved", None


def note_brief(accounts, terminal, dispatch, *, sent):
    kind = f"worker_brief:{terminal}"
    prior = accounts.check_state(kind)["result"] or {}
    checked_at = max(time(), float(prior.get("checked_at") or 0) + 0.001)
    accounts.record_check(kind, {"checked_at": checked_at, "dispatch": dispatch, "sent": sent})


def recovered_session(loop, project, state, orca, request, issued, saved, found):
    from fleet.loop.run.actions import MANAGED_LEASE_ROUTES
    from fleet.loop.run.briefs import round_brief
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
        reject_account(orca, loop.accounts, request, found["dispatch"], found["terminal"], saved, ran_on)
        return "clear", None
    session = LeaseSession(found["dispatch"], found["terminal"], saved["host"], account, saved["route"], saved["tier"])
    remote = session.host != loop.local_host
    if remote and not worktree:
        return "unresolved", None
    try:
        held = holds_dispatch(read_published(orca, loop.accounts, session.terminal, remote=remote), session.dispatch)
    except (OrcaError, OSError, ValueError, AccountsStoreError):
        return "unresolved", None
    outstanding = brief_outstanding(loop.accounts.check_state(f"worker_brief:{session.terminal}")["result"],
                                    session.dispatch)
    if not held or outstanding:
        try:
            _, info = read_ticket(decision_issue(loop.tracking, project.repository, state.issue), loop.machine["tiers"])
            brief = saved.get("brief") or round_brief(orca, project, info, state, remote=remote)
            note_brief(loop.accounts, session.terminal, session.dispatch, sent=False)
            if not held:
                values = lease_environment(project.repository, state.issue, "coder", project.database,
                                           remote_worktree=worktree if remote else None,
                                           tracking_url=loop.tracking.url if remote else None)
                run = saved.get("run") if launched(session.dispatch) else None
                publish_environment(orca, loop.accounts, session, values, run=run)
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


def note_worker_refusal(accounts, request, issued, **proof):
    return accounts.retire_start(request, issued, worker_start_key(issued), time(), **proof)


def replacement_lock(database, issue, role, *, blocking=True):
    return host_lock(f"replacement-{retry_id(f'{Path(database).resolve()}:{issue}:{role}')}", blocking=blocking)


def recover_idle_replacement(orca, accounts, database, lease):
    try:
        with replacement_lock(database, lease.issue, lease.role, blocking=False):
            recover_replacement(orca, accounts, database, lease)
    except BlockingIOError:
        pass


def recover_replacement(orca, accounts, database, lease):
    old = lease.session
    with open_project(database) as store:
        request = store.replacement_request(old.dispatch)
        if request is None:
            return
        issued = worker_request(accounts, request)
        key = worker_start_key(issued)
        intent = accounts.check_state(key)["result"]
        if intent is None and issued != request:
            store.cancel_replacement(request)
            return
        if intent is not None and intent.get("prepare_base") is not True:
            worker = accounts.reservations(seats.replacement_worker, key)
            if not worker and intent.get("host") == old.host:
                kind, found = read_record(orca, issued, intent)
                if kind == "accepted":
                    accounts.reservations(seats.note_dispatch, key, host=old.host, **found)
                    worker = accounts.reservations(seats.replacement_worker, key)
            if not worker:
                return
            dispatch = worker["dispatch"]
            if worker["exited_at"] is None and (worker["host"] != old.host or not gone(orca, dispatch, worker)):
                return
            if note_worker_refusal(accounts, request, issued, dispatch=dispatch):
                store.cancel_replacement(request)
            return
        known = accounts.reservations(seats.custody, old.dispatch) | {"terminal": old.terminal}
        if gone(orca, old.dispatch, known) and (intent is None or note_worker_refusal(accounts, request, issued)):
            store.cancel_replacement(request)


def retire_restart_collision(orca, accounts, request, issued, *, fresh):
    if not fresh:
        try:
            if not settled_worker_start(orca, retry_id(issued)):
                return False
        except (OrcaError, OSError):
            return False
    return note_worker_refusal(accounts, request, issued)


def exited(orca, dispatch, terminal):
    try:
        info = orca.worker_state(dispatch, terminal=terminal)
    except OrcaError as error:
        if error.code in GONE:
            return True
        raise
    worker, resource, harness = info.get("worker") or {}, info.get("terminalResource") or {}, read_harness(info, 0)
    return (worker.get("state") in {"stopped", "lost"} or resource.get("releaseState") == "released"
            or harness["liveness"] in ("exited", "dead") or harness["terminal_state"] in ("exited", "released")
            or harness["connected"] is False)


def stop_confirmed(orca, accounts, dispatch, terminal):
    known = accounts.reservations(seats.custody, dispatch)
    try:
        if launched(dispatch):
            try:
                orca.stop_worker(dispatch, terminal=terminal)
            except OrcaError:
                pass
            proven = bool(known.get("worktree") and known.get("pane")) and stopped(
                orca, known["worktree"], terminal, known.get("pane"), known.get("execution_host"))
        else:
            try:
                orca.stop_worker(dispatch, terminal=terminal)
            except OrcaError as error:
                if error.code not in GONE:
                    raise
            proven = exited(orca, dispatch, terminal)
    except OrcaError:
        return False
    if proven:
        accounts.reservations(seats.record_exit, dispatch, time())
    return proven


def stop_reserved_worker(orca, accounts, request, dispatch, terminal):
    if not stop_confirmed(orca, accounts, dispatch, terminal):
        return False
    note_worker_refusal(accounts, request, worker_request(accounts, request), dispatch=dispatch)
    return True


def reject_account(orca, accounts, request, dispatch, terminal, intent, ran_on):
    if not stop_reserved_worker(orca, accounts, request, dispatch, terminal):
        raise OrcaError(f"Orca has not confirmed the misrouted worker {dispatch} stopped; its seat stays held")
    accounts.record_check(f"account_mismatch:{dispatch}", intent | {"ran_on": ran_on, "checked_at": time()})


def fence(orca, accounts, session):
    return orca is not None and stop_confirmed(orca, accounts, session.dispatch, session.terminal)


def gone(orca, dispatch, known):
    try:
        if launched(dispatch):
            return bool(known.get("worktree")) and absent(
                orca, known["worktree"], known.get("terminal"), known.get("pane"), known.get("execution_host"))
        return exited(orca, dispatch, known.get("terminal"))
    except OrcaError:
        return False


def reconcile(orcas, accounts, configured, down=()):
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


def settle_displaced(orcas, accounts, configured, databases, proven, down):
    try:
        moved, held = displaced_workers(databases, configured, proven)
    except StoreError:
        return []
    pending = accounts.reservations(seats.unresolved)
    pending = {dispatch: known for dispatch, known in pending.items() if dispatch not in held} | {
        dispatch: {**accounts.reservations(seats.custody, dispatch), **known} for dispatch, known in moved.items()}
    settled = []
    for dispatch, known in pending.items():
        orca = orcas.get(known.get("host"))
        if orca is not None and known.get("host") not in down and gone(orca, dispatch, known):
            accounts.reservations(seats.record_exit, dispatch, time())
            settled.append(dispatch)
    return settled


def watch_exits(orcas, accounts, database, proven, down):
    now = time()
    confirmed = False
    for known in events.watched(database):
        dispatch, host = known["dispatch"], known["host"]
        terminal = known["terminal"]
        reservation = accounts.reservations(seats.custody, dispatch)
        proved = dispatch in proven and (reservation.get("host"), reservation.get("terminal")) == (host, terminal)
        if proved or (host in orcas and host not in down and gone(orcas[host], dispatch, reservation | known)):
            confirmed |= events.confirm_exit(database, dispatch, now, terminal=terminal, host=host)
    events.forget_confirmed_exits(database)
    if confirmed:
        accounts.request_check("loop", follow_up=True)
