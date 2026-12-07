from pathlib import Path
from time import time

from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.custody import host_lock
from fleet.orca.failure import opened_terminals, settled_worker_start
from fleet.orca.harness import read_harness
from fleet.orca.launch import absent, launched, stopped
from fleet.store import StoreError, displaced_workers, events, open_project, seats

GONE = {"dispatch_not_found", "dispatch_inactive"}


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
        intent = accounts.check_state(worker_start_key(issued))["result"]
        if intent is not None and intent.get("prepare_base") is not True:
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


def settle_start(orca, accounts, request):
    issued = worker_request(accounts, request)
    if accounts.check_state(worker_start_key(issued))["result"] is None:
        return True
    if settled_worker_start(orca, retry_id(issued)):
        note_worker_refusal(accounts, request, issued)
        return True
    status = orca.call("orchestration", "request-show", "--request", retry_id(issued), "--full")
    receipt = status.get("receipt") or {}
    terminals = opened_terminals(receipt)
    if status.get("state") != "completed" or not receipt.get("dispatchId") or len(terminals) != 1:
        return False
    return stop_reserved_worker(orca, accounts, request, receipt["dispatchId"], terminals[0])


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
    for known in events.watched(database):
        dispatch, host = known["dispatch"], known["host"]
        if dispatch in proven or (host in orcas and host not in down and gone(
                orcas[host], dispatch, {**accounts.reservations(seats.custody, dispatch), **known})):
            events.confirm_exit(database, dispatch, now)
    events.forget_confirmed_exits(database)
