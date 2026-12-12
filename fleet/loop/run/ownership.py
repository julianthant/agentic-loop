import json
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import time

from fleet.loop.run.custody import gone, replacement_lock, stop_confirmed, worker_request, worker_start_key
from fleet.loop.run.start_receipts import read_record
from fleet.orca import OrcaError
from fleet.orca.launch import accepted_launch
from fleet.orca.worker_environment import withdraw_environment
from fleet.store import StoreError, displaced_workers, open_project, seats
from fleet.store.accounts import AccountsStoreError
from fleet.store.submissions import cleanup_lock, launch_owned


def settle_displaced(orcas, accounts, configured, databases, proven, down):
    try:
        moved, held = displaced_workers(databases, configured, proven)
    except StoreError:
        return []
    pending = accounts.reservations(seats.unresolved)
    settled = []
    for worker in accounts.reservations(seats.replacements):
        dispatch, host = worker["dispatch"], worker["host"]
        pending.pop(dispatch, None)
        moved.pop(dispatch, None)
        if dispatch in held or host in down or host not in orcas:
            continue
        try:
            database, issue, role = json.loads(worker["slot"])
            if database not in databases or not Path(database).is_file():
                continue
            with replacement_lock(database, issue, role, blocking=False):
                if dispatch is None:
                    worker = resolve_receipt(orcas[host], accounts, worker)
                    if not worker or worker["dispatch"] in held:
                        continue
                if retire_orphan(orcas[host], accounts, configured, database, worker):
                    settled.append(worker["dispatch"])
        except (OSError, StoreError, AccountsStoreError, OrcaError, ValueError):
            continue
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
    if known := accounts.reservations(seats.replacement_worker, key):
        return worker | known
    issued = worker_request(accounts, worker["replacement"])
    saved = accounts.check_state(key)["result"]
    if worker_start_key(issued) != key or not saved or saved.get("prepare_base"):
        return None
    if operation := saved.get("operation"):
        found = accepted_launch(issued, operation)
    else:
        kind, found = read_record(orca, issued, saved)
        if kind != "accepted":
            return None
    if not found or not all(isinstance(found[field], str) and found[field].strip()
                            for field in ("dispatch", "terminal")):
        return None
    accounts.reservations(seats.note_dispatch, key, found["dispatch"], terminal=found["terminal"],
                          host=worker["host"], worktree=found.get("worktree"), pane=found.get("pane"),
                          execution_host=found.get("execution_host") or saved.get("execution_host"))
    return worker | accounts.reservations(seats.replacement_worker, key)


def retire_orphan(orca, accounts, configured, database, worker):
    dispatch, terminal, host = worker["dispatch"], worker["terminal"], worker["host"]
    request = worker["replacement"]
    if worker_start_key(worker_request(accounts, request)) != worker["request"]:
        request = None
    with open_project(database, accounts=configured) as store:
        if launch_owned(store, dispatch, request, host, terminal):
            return False
    already_exited = worker["exited_at"] is not None
    absent = already_exited or gone(orca, dispatch, accounts.reservations(seats.custody, dispatch))
    with cleanup_admission(accounts, configured, database, request, dispatch, host, terminal) as allowed:
        if not allowed:
            return False
        if absent and not already_exited:
            accounts.reservations(seats.record_exit, dispatch, time())
        confirmed = absent or stop_confirmed(orca, accounts, dispatch, terminal)
        withdraw_environment(orca, accounts, terminal, dispatch, remote=host != configured.get("local_host", "local"))
        if confirmed:
            accounts.reservations(seats.finish_replacement, worker["request"], dispatch)
        return confirmed and not already_exited


@contextmanager
def cleanup_admission(accounts, configured, database, request, dispatch, host, terminal):
    databases = accounts.reservations(seats.served)
    if database not in databases:
        yield False
        return
    with ExitStack() as locks:
        for path in databases:
            if not Path(path).is_file():
                yield False
                return
            with open_project(path, accounts=configured) as store, store.question_admission():
                owned = launch_owned(store, dispatch, request if path == database else None, host, terminal)
                if not owned:
                    locks.enter_context(cleanup_lock(path, dispatch, host, terminal))
            if owned:
                yield False
                return
        yield True
