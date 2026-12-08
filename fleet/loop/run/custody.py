from pathlib import Path
from time import time
from uuid import UUID

from fleet.orca.adapter import OrcaError, retry_id
from fleet.orca.custody import host_lock
from fleet.orca.failure import discovery_retry, opened_terminals, settled_worker_start
from fleet.orca.harness import read_harness
from fleet.orca.launch import UNKNOWN_LAUNCH, absent, launch_dispatch, launched, stopped
from fleet.store import LeaseSession, StoreError, displaced_workers, events, open_project, seats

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


def start_status(orca, request):
    command = ("orchestration", "request-show", "--request", str(request), "--full")
    status = orca.call(*command)
    host = getattr(orca, "environment", None)
    if status.get("state") == "absent" and host not in (None, "local"):
        return orca.call(*command, "--on", host)
    return status


def recover_start(orca, issued, saved, worktree, title):
    agent, model, effort = saved["route"].split("/")
    if operation := saved.get("operation"):
        if not worktree:
            return None
        return orca.start_worker(worktree=worktree, agent=agent, model=model, effort=None if effort == "-" else effort,
                                 account=saved["orca_account"], run=saved["run"], brief=saved["brief"],
                                 title=f"{title} · {model}", request=issued, goal_first=True, operation=operation,
                                 launch_host=saved.get("execution_host"))
    request = retry_id(issued)
    status = start_status(orca, request)
    receipt = status.get("receipt") or {}
    if agent == "codex" and (receipt.get("state"), receipt.get("turnStart")) == ("outcome_unknown", "unobserved"):
        retry = start_status(orca, discovery_retry(UUID(request)))
        if retry.get("state") != "absent":
            status, receipt = retry, retry.get("receipt") or {}
    if (status.get("state"), status.get("method")) != ("completed", "orchestration.workerStart"):
        return None
    dispatch = receipt.get("dispatchId")
    terminals = [effect["id"] for effect in receipt.get("effects") or []
                 if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
    if dispatch and len(terminals) == 1:
        return {"dispatch": dispatch, "terminal": terminals[0]}
    if not dispatch and (receipt.get("state") or receipt.get("status")) == "failed" and not opened_terminals(receipt):
        return {}
    return None


def conflict_launch(loop, project, state, request):
    issued = worker_request(loop.accounts, request)
    saved = loop.accounts.check_state(worker_start_key(issued))["result"]
    if saved and saved.get("prepare_base") is True:
        return "unissued", None
    kind, found = read_record(loop.orcas[state.host], issued, saved, state.worktree)
    if kind == "accepted" and saved:
        return "accepted", recovered_session(loop, project, state, issued, saved, found)
    if kind == "unissued" and saved:
        return "unissued", None
    if saved or kind == "unresolved":
        return "unresolved", None
    return "clear", None


def read_record(orca, issued, saved, worktree):
    try:
        if saved and saved.get("operation"):
            return goal_record(orca, issued, saved, worktree or saved.get("created_worktree"))
        return worker_record(start_status(orca, retry_id(issued)))
    except (OrcaError, OSError):
        return "unresolved", None


def goal_record(orca, issued, saved, worktree):
    if not worktree:
        return "unresolved", None
    agent, model, effort = saved["route"].split("/")
    try:
        result = orca.call("agent", "launch", "--agent", agent, "--worktree", f"path:{worktree}", "--model", model,
                           *(("--effort", effort) if effort and effort != "-" else ()), "--surface", "terminal",
                           "--prompt", saved.get("brief") or "", "--retry-launch", saved["operation"])
    except OrcaError as error:
        if error.refused and error.code not in UNKNOWN_LAUNCH:
            return "unissued", None
        return "unresolved", None
    outcome = result.get("outcome") or {}
    handle = outcome.get("handle") if outcome.get("kind") == "terminal" else None
    if not handle or (result.get("prompt") or {}).get("outcome") != "handed-to-terminal":
        return "unresolved", None
    return "accepted", {"dispatch": launch_dispatch(issued), "terminal": handle, "pane": outcome.get("paneKey"),
                        "execution_host": outcome.get("executionHostId")}


def worker_record(status):
    status = status or {}
    receipt = status.get("receipt") or {}
    if (status.get("state"), status.get("method")) == ("completed", "orchestration.workerStart"):
        dispatch = receipt.get("dispatchId")
        terminals = [effect["id"] for effect in receipt.get("effects") or []
                     if effect.get("kind") == "terminal" and effect.get("role") == "agent" and effect.get("id")]
        if dispatch and len(terminals) == 1:
            return "accepted", {"dispatch": dispatch, "terminal": terminals[0], "pane": receipt.get("paneKey"),
                                "execution_host": receipt.get("executionHostId")}
        if not dispatch and (receipt.get("state") or receipt.get("status")) == "failed" and not opened_terminals(receipt):
            return "unissued", None
        return "unresolved", None
    if status.get("state") == "absent":
        return "absent", None
    return "unresolved", None


def recovered_session(loop, project, state, issued, saved, found):
    from fleet.loop.run.actions import MANAGED_LEASE_ROUTES

    session = LeaseSession(found["dispatch"], found["terminal"], saved["host"], saved["account"], saved["route"],
                           saved["tier"])
    loop.accounts.reservations(seats.note_dispatch, worker_start_key(issued), found["dispatch"],
                               terminal=found["terminal"], host=saved["host"],
                               worktree=state.worktree or saved.get("created_worktree"), pane=found.get("pane"),
                               execution_host=found.get("execution_host") or saved.get("execution_host"))
    with open_project(project.database, accounts=loop.machine["accounts"]) as store:
        owned = store.open_round_lease(state, session, base=saved.get("base"),
                                        managed=session.route.startswith(MANAGED_LEASE_ROUTES))
    return session if owned else None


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
