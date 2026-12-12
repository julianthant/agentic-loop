import json
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import time

from fleet.config.machine import load_machine, orca_target
from fleet.config.project import ConfigError
from fleet.loop.run.custody import GONE, exited, gone, observed_exit, replacement_lock, worker_request, worker_start_key
from fleet.loop.run.start_receipts import read_record
from fleet.orca import Orca, OrcaError
from fleet.orca.custody import host_lock
from fleet.orca.adapter import retry_id
from fleet.orca.failure import TERMINAL_GONE
from fleet.orca.launch import accepted_launch, launched
from fleet.orca.worker_environment import local_store, withdraw_environment
from fleet.store import StoreError, displaced_workers, open_project, seats
from fleet.store.accounts import AccountsStoreError
from fleet.store.submissions import cleanup_lock, competing_claim, launch_owned


def settle_displaced(orcas, accounts, configured, databases, proven, down):
    try:
        moved, held = displaced_workers(databases, configured, proven)
    except StoreError:
        accounts.reservations(seats.blocked_scan, True)
        return []
    accounts.reservations(seats.blocked_scan, False)
    pending = accounts.reservations(seats.unresolved)
    settled = []
    for worker in accounts.reservations(seats.replacements):
        dispatch, host = worker["dispatch"], worker["host"]
        pending.pop(dispatch, None)
        if not worker["uncertain"] or launched(dispatch):
            moved.pop(dispatch, None)
        if dispatch in held or worker["uncertain"]:
            continue
        try:
            database, issue, role = json.loads(worker["slot"])
            if database not in databases or not Path(database).is_file():
                accounts.reservations(seats.flag_replacement, worker["request"], seats.BLOCKED_SCAN)
                continue
            with replacement_lock(database, issue, role, blocking=False):
                if host in down or host not in orcas:
                    accounts.reservations(seats.flag_replacement, worker["request"], "launch host unavailable")
                    continue
                if retired := retire_orphan(orcas[host], accounts, configured, worker["request"]):
                    settled.append(retired)
        except BlockingIOError:
            continue
        except (OSError, StoreError, AccountsStoreError, OrcaError, ValueError):
            accounts.reservations(seats.flag_replacement, worker["request"], seats.BLOCKED_SCAN)
    pending = {dispatch: known for dispatch, known in pending.items() if dispatch not in held} | {
        dispatch: {**accounts.reservations(seats.custody, dispatch), **known} for dispatch, known in moved.items()}
    for dispatch, known in pending.items():
        orca = orcas.get(known.get("host"))
        if orca is not None and known.get("host") not in down and gone(orca, dispatch, known):
            accounts.reservations(seats.record_exit, dispatch, time())
            settled.append(dispatch)
    return settled


def resolve_receipt(orca, accounts, worker):
    key = worker["request"]
    issued = worker_request(accounts, worker["replacement"])
    saved = accounts.check_state(key)["result"]
    if worker_start_key(issued) != key or not saved or saved.get("prepare_base"):
        return None
    if operation := saved.get("operation"):
        found = accepted_launch(issued, operation)
    else:
        kind, found = read_record(orca, issued, saved)
        if kind == "absent" and worker["incumbent"]:
            database, issue, role = json.loads(worker["slot"])
            with open_project(database) as store:
                if any((lease.issue, lease.role, lease.session.dispatch) == (issue, role, worker["incumbent"])
                       for lease in store.list_leases()):
                    return worker
        if kind != "accepted":
            return None
    if not found or not all(isinstance(found[field], str) and found[field].strip()
                            for field in ("dispatch", "terminal")):
        return None
    accounts.reservations(seats.note_dispatch, key, found["dispatch"], terminal=found["terminal"],
                          host=worker["host"], worktree=found.get("worktree"), pane=found.get("pane"),
                          execution_host=found.get("execution_host") or saved.get("execution_host"))
    return worker | accounts.reservations(seats.replacement_worker, key)


def observe(orca, worker, *, incumbent=False):
    dispatch, terminal = worker["dispatch"], worker["terminal"]
    if not terminal:
        return "missing terminal handle"
    if launched(dispatch):
        host, pane, worktree = worker["execution_host"], worker["pane"], worker["worktree"]
        if not host:
            return "agent launch receipt lacks an execution host"
        if not pane or not worktree:
            return "incomplete terminal handle evidence"
        listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
        matches = [(row.get("handle"), row.get("recordedPaneKey"), row.get("executionHostId"))
                   for row in listing.get("terminals") or []
                   if row.get("handle") == terminal or row.get("recordedPaneKey") == pane]
        if listing.get("truncated") or matches != [(terminal, pane, host)]:
            return "stale or ambiguous terminal handle"
        return "live"
    info = orca.worker_state(dispatch, terminal=terminal)
    resource, current = info.get("terminalResource") or {}, info.get("worker") or {}
    handles = {resource.get("terminalHandle"), current.get("agentTerminalHandle")} - {None}
    if current.get("dispatchId", dispatch) != dispatch or (handles and handles != {terminal}):
        return "stale or ambiguous worker handle"
    if not handles:
        return "gone" if incumbent and observed_exit(info) else "stale or ambiguous worker handle"
    return "exited" if observed_exit(info) else "live"


def fence(orca, accounts, configured, database, lease, request):
    if orca is None:
        return False
    old = lease.session
    database = str(Path(database).resolve())
    key = accounts.reservations(seats.predecessor, database, lease, request, time())
    worker = next(iter(accounts.reservations(seats.replacements, key)), None)
    if not worker or worker["uncertain"]:
        return False
    if worker["exited_at"] is not None:
        return True
    try:
        status = observe(orca, worker, incumbent=True)
    except OrcaError as error:
        status = "gone" if error.code in GONE and not launched(old.dispatch) else "cannot verify current terminal handle"
    except (OSError, AttributeError, TypeError):
        status = "cannot verify current terminal handle"
    if status not in ("live", "exited", "gone"):
        if launched(old.dispatch):
            accounts.reservations(seats.flag_replacement, key, status)
        return False
    with cleanup_admission(accounts, configured, database, request, old.dispatch, old.host, old.terminal,
                           incumbent=lease) as allowed:
        if not allowed:
            return False
        if status != "gone":
            if not accounts.reservations(seats.flag_replacement, key, "predecessor close unconfirmed"):
                return False
            if not close_exact(orca, old.dispatch, old.terminal):
                return False
        accounts.reservations(seats.confirm_replacement, key, old.dispatch, time())
        return True


def close_exact(orca, dispatch, terminal, *, predecessor=True):
    try:
        if launched(dispatch):
            guarded_close(orca, terminal, dispatch=dispatch, action="exact")
            return True
        guarded_close(orca, terminal, dispatch=dispatch, action="stop" if predecessor else "dispatch")
        return exited(orca, dispatch, terminal)
    except (OSError, OrcaError):
        return False


def retire_predecessor(orca, accounts, configured, database, lease, request):
    key = accounts.reservations(seats.predecessor, database, lease, request, time())
    try:
        retire_orphan(orca, accounts, configured, key, predecessor=True)
    except (OSError, OrcaError, StoreError, AccountsStoreError):
        accounts.reservations(seats.flag_replacement, key, seats.BLOCKED_SCAN)
        return False
    return lease.session.dispatch in accounts.reservations(seats.exits)


def retire_orphan(orca, accounts, configured, key, *, predecessor=False, misrouted=None):
    worker = next(iter(accounts.reservations(seats.replacements, key)), None)
    if not worker or worker["uncertain"]:
        return
    if misrouted and any(worker[field] != misrouted[field] for field in ("dispatch", "terminal")):
        return
    database, _, _ = json.loads(worker["slot"])
    request = worker["replacement"]
    if misrouted or predecessor or worker_start_key(worker_request(accounts, request)) != key:
        request = None
    with open_project(database, accounts=configured) as store:
        if launch_owned(store, worker["dispatch"], request, worker["host"], worker["terminal"]):
            return
    if not worker["dispatch"]:
        worker = resolve_receipt(orca, accounts, worker)
        if not worker:
            accounts.reservations(seats.flag_replacement, key, "unresolved launch dispatch")
            return
        if not worker["dispatch"]:
            return
    dispatch, terminal, host = worker["dispatch"], worker["terminal"], worker["host"]
    try:
        status = "exited" if worker["exited_at"] is not None else observe(orca, worker)
    except (OSError, OrcaError, AttributeError, TypeError):
        status = "cannot verify current terminal handle"
    with cleanup_admission(accounts, configured, database, request, dispatch, host, terminal) as allowed:
        if not allowed:
            return
        if status == "live":
            if not accounts.reservations(seats.flag_replacement, key, "worker close unconfirmed"):
                return
            if not close_exact(orca, dispatch, terminal, predecessor=predecessor):
                return
        elif status != "exited":
            accounts.reservations(seats.flag_replacement, key, status)
            return
        accounts.reservations(seats.confirm_replacement, key, dispatch, time())
        withdraw_environment(orca, accounts, terminal, dispatch, remote=host != configured.get("local_host", "local"))
        accounts.reservations(seats.finish_replacement, key, dispatch)
        if worker["exited_at"] is None:
            return dispatch


@contextmanager
def cleanup_admission(accounts, configured, database, request, dispatch, host, terminal, *, incumbent=None):
    databases = accounts.reservations(seats.served)
    if database not in databases:
        raise StoreError(seats.BLOCKED_SCAN)
    with ExitStack() as locks:
        for path in databases:
            if not Path(path).is_file():
                raise StoreError(seats.BLOCKED_SCAN)
            with open_project(path, accounts=configured) as store, store.question_admission():
                owned = launch_owned(store, dispatch, request if path == database else None, host, terminal,
                                     incumbent=incumbent if path == database else None)
                if not owned:
                    locks.enter_context(cleanup_lock(path, dispatch, host, terminal))
            if owned:
                yield False
                return
        token = _admitted.set((dispatch, terminal))
        try:
            yield True
        finally:
            _admitted.reset(token)


_admitted = ContextVar("cleanup_identity", default=None)
_launch = ContextVar("worker_launch", default=(None, None))


def close_blocked(accounts, database, lease, key):
    session = lease.session
    database = str(Path(database).resolve())
    try:
        machine = load_machine()
        with cleanup_admission(accounts, machine["accounts"], database, None, session.dispatch,
                               session.host, session.terminal) as allowed:
            if not allowed:
                accounts.reservations(seats.flag_replacement, key, "blocked worker has a competing claim")
                return
            if not accounts.reservations(seats.flag_replacement, key, "blocked worker close unconfirmed"):
                return
            orca = Orca(timeout=10, **orca_target(machine, session.host))
            guarded_close(orca, session.terminal, dispatch=session.dispatch, action="exact")
            accounts.reservations(seats.confirm_replacement, key, session.dispatch, time())
    except (ConfigError, OrcaError, OSError, StoreError, AccountsStoreError):
        accounts.reservations(seats.flag_replacement, key, "blocked worker close unconfirmed")


def hold_action(accounts, target, owner, dispatch, terminal, reason):
    if target:
        accounts.reservations(seats.hold_action, target["request"], reason)
    elif owner and owner != "recorded" and owner[0] and Path(owner[0]).is_file():
        database, issue, role = owner
        with open_project(database) as store:
            lease = next((row for row in store.list_leases()
                          if (row.issue, row.role, row.session.dispatch, row.session.terminal)
                          == (issue, role, dispatch, terminal)), None)
        if lease:
            request = retry_id(f"guard:{database}:{issue}:{role}:{dispatch}:{terminal}")
            key = accounts.reservations(seats.predecessor, database, lease, request, time())
            accounts.reservations(seats.flag_replacement, key, reason)


@contextmanager
def action_guard(accounts, key, dispatch, terminal, host, owner, database, action):
    if _admitted.get() == (dispatch, terminal):
        yield
        return
    accounts = accounts or local_store()
    target, admitted = None, False
    try:
        databases = set()
        if Path(accounts.path).is_file():
            databases.update(accounts.reservations(seats.served))
            target = accounts.reservations(seats.action_target, dispatch, terminal, key)
        if target:
            if key and target["dispatch"]:
                if (terminal and target["terminal"] != terminal
                        or action != "launch" and dispatch != target["dispatch"]):
                    raise OrcaError("worker action conflicts with the recorded identity")
                dispatch, terminal = target["dispatch"], target["terminal"]
            host = host or target["host"]
            if target["slot"]:
                database = database or target["slot"][0]
                if owner == "recorded":
                    owner = target["slot"]
            retry_stop = (action == "stop" and target["uncertain"] == "worker close unconfirmed"
                          and target["request"] == target["replacement"])
            if target["uncertain"] and not owner and not retry_stop:
                raise OrcaError("worker action awaits operator release", "pane_unconfirmed" if action == "agent" else None)
        if owner == "recorded":
            owner = None
        if owner and owner[0] and Path(owner[0]).is_file():
            database = owner[0]
        if database:
            database = str(Path(database).resolve())
            databases.add(database)
        if not databases and action not in ("launch", "agent", "transport"):
            raise OrcaError(seats.BLOCKED_SCAN)
        with ExitStack() as locks:
            for path in sorted(databases):
                if not Path(path).is_file():
                    raise OrcaError(seats.BLOCKED_SCAN)
                with open_project(path) as store, store.question_admission():
                    if competing_claim(store, dispatch, host, terminal, owner[1:] if owner and path == database else None):
                        raise OrcaError("worker identity has a competing claim")
                    locks.enter_context(cleanup_lock(path, dispatch, host, terminal))
            admitted = True
            yield
    except OrcaError as error:
        if admitted and action == "exact" and error.code in TERMINAL_GONE:
            raise
        if not admitted or action not in ("launch", "agent", "transport"):
            hold_action(accounts, target, owner, dispatch, terminal,
                        "worker close unconfirmed" if admitted and error.code != "handle_mismatch" else str(error))
        raise
    except (StoreError, AccountsStoreError, OSError) as error:
        if not admitted or action not in ("launch", "agent", "transport"):
            hold_action(accounts, target, owner, dispatch, terminal,
                        "worker close unconfirmed" if admitted else seats.BLOCKED_SCAN)
        raise OrcaError(seats.BLOCKED_SCAN) from error


def guarded_close(orca, terminal=None, *, dispatch=None, action="terminal", accounts=None, host=None,
                  owner=None, database=None, command=None, timeout=None, launch=None, operation=None, start=None):
    if action == "start":
        request = launch["request"]
        with host_lock(f"launch-{retry_id(request)}"):
            token = _launch.set((accounts, worker_start_key(request)))
            try:
                return start(**launch)
            finally:
                _launch.reset(token)
    active, key = _launch.get()
    accounts = accounts or active
    if action == "transport":
        key = None
    if not (dispatch or terminal or action == "launch" and key):
        raise OrcaError("missing worker identity")
    with action_guard(accounts, key, dispatch, terminal, host, owner, database, action):
        if action in ("stop", "dispatch", "discovery"):
            if not terminal or not dispatch:
                raise OrcaError("missing worker handle")
            if not launched(dispatch):
                info = orca.stop_target(dispatch, terminal=terminal)
                worker = info.get("worker", {}) if isinstance(info, dict) else None
                resource = info.get("terminalResource", {}) if isinstance(info, dict) else None
                if not isinstance(worker, dict) or not isinstance(resource, dict):
                    raise OrcaError("invalid worker handle evidence", "handle_mismatch")
                handles = [value for value in (worker.get("agentTerminalHandle"), resource.get("terminalHandle"))
                           if value is not None]
                if (info.get("dispatchId", dispatch) != dispatch or worker.get("dispatchId", dispatch) != dispatch
                        or not handles or any(value != terminal for value in handles)):
                    raise OrcaError("worker handle changed or unavailable", "handle_mismatch")
            try:
                return orca.stop_worker(dispatch, terminal=terminal)
            except OrcaError as error:
                if action != "stop" or error.code not in GONE:
                    raise
                return orca.close_terminal(terminal)
        if action == "terminal":
            return orca.close_terminal(terminal)
        if action == "tab":
            return orca.call("terminal", "close", "--terminal", terminal, "--tab")
        if action in ("exact", "transport"):
            return orca.call("terminal", "close", "--terminal", terminal, **({"timeout": timeout} if timeout else {}))
        if action == "agent":
            return orca.call("agent", "launch", *command, "--retry-launch", operation)
        if action == "launch" and command[:2] == ("orchestration", "worker-start"):
            return orca.call(*command, timeout=timeout)
        raise OrcaError("unknown worker action")
