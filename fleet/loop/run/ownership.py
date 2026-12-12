import json
from pathlib import Path
from time import time

from fleet.loop.run.custody import gone, replacement_lock, stop_confirmed, worker_request, worker_start_key
from fleet.orca import OrcaError
from fleet.orca.worker_environment import withdraw_environment
from fleet.store import StoreError, displaced_workers, open_project, seats
from fleet.store.accounts import AccountsStoreError
from fleet.store.submissions import launch_owned


def settle_displaced(orcas, accounts, configured, databases, proven, down):
    try:
        moved, held = displaced_workers(databases, configured, proven)
    except StoreError:
        moved, held, pending = {}, set(), {}
    else:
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
                if retire_orphan(orcas[host], accounts, configured, database, worker):
                    settled.append(dispatch)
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


def retire_orphan(orca, accounts, configured, database, worker):
    dispatch, terminal, host = worker["dispatch"], worker["terminal"], worker["host"]
    request = worker["replacement"]
    if worker_start_key(worker_request(accounts, request)) != worker["request"]:
        request = None

    def owned():
        with open_project(database, accounts=configured) as store:
            return launch_owned(store, dispatch, request, host, terminal)

    if owned():
        return False
    already_exited = worker["exited_at"] is not None
    confirmed = already_exited
    if not confirmed:
        absent = gone(orca, dispatch, accounts.reservations(seats.custody, dispatch))
        if owned():
            return False
        if absent:
            accounts.reservations(seats.record_exit, dispatch, time())
            confirmed = True
        else:
            confirmed = stop_confirmed(orca, accounts, dispatch, terminal)
            if owned():
                return False
    withdraw_environment(orca, accounts, terminal, dispatch, remote=host != configured.get("local_host", "local"))
    if confirmed:
        accounts.reservations(seats.finish_replacement, worker["request"], dispatch)
    return confirmed and not already_exited
