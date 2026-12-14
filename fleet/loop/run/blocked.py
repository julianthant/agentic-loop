import json
from pathlib import Path
from time import time

from fleet.config.machine import load_machine, orca_target
from fleet.config.project import ConfigError
from fleet.loop.run.ownership import cleanup_admission, guarded_close, observe
from fleet.loop.run.terminal_proof import terminal_gone
from fleet.orca import Orca, OrcaError
from fleet.orca.launch import launched, listing_absent
from fleet.store import StoreError, seats
from fleet.store.accounts import AccountsStoreError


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
            orca = Orca(timeout=10, **orca_target(machine, session.host))
            attempt(orca, accounts, key, session.dispatch, session.host, session.terminal, None, "exact")
    except (ConfigError, OrcaError, OSError, StoreError, AccountsStoreError):
        accounts.reservations(seats.flag_replacement, key, seats.BLOCKED_CLOSE)


def attempt(orca, accounts, key, dispatch, host, terminal, previous, action):
    identity = key, dispatch, host, terminal
    if not accounts.reservations(seats.blocked_attempt, *identity, previous, seats.BLOCKED_CLOSE):
        return False
    try:
        guarded_close(orca, terminal, dispatch=dispatch, action=action)
    except OrcaError as error:
        if error.refused:
            accounts.reservations(seats.blocked_attempt, *identity, seats.BLOCKED_CLOSE, seats.CLOSE_REFUSED)
        return False
    return accounts.reservations(seats.confirm_replacement, *identity, time())


def resume_blocked(orca, accounts, worker, host, terminal):
    if (worker["host"], worker["terminal"]) != (host, terminal):
        return False
    dispatch, key = worker["dispatch"], worker["request"]
    if worker["exited_at"] is not None:
        return True
    slot = json.loads(worker["slot"] or "null")
    if not slot:
        return False
    try:
        proof = bool(worker["uncertain"]) and terminal_gone(orca, worker)
        if proof:
            return accounts.reservations(seats.confirm_replacement, key, dispatch, host, terminal, time())
        with cleanup_admission(accounts, None, slot[0], None, dispatch, host, terminal) as allowed:
            if not allowed:
                accounts.reservations(seats.hold_action, key, "worker identity has a competing claim")
                return False
            reason = worker["uncertain"]
            if reason in (None, seats.CLOSE_REFUSED):
                return attempt(orca, accounts, key, dispatch, host, terminal, reason, "dispatch")
            return proof is not None and resolve_close(orca, accounts, worker)
    except (OrcaError, OSError, StoreError, AccountsStoreError):
        accounts.reservations(seats.hold_action, key, seats.BLOCKED_SCAN)
        return False


def resolve_close(orca, accounts, worker):
    if worker["uncertain"] not in (seats.BLOCKED_CLOSE, "worker close unconfirmed"):
        return False
    dispatch, host, terminal = worker["dispatch"], worker["host"], worker["terminal"]
    if not host or not terminal:
        return False
    try:
        if launched(dispatch):
            if not (worker["worktree"] and worker["pane"] and worker["execution_host"]):
                return False
            listing = orca.call("terminal", "list", "--worktree", f"path:{worker['worktree']}", "--limit", "1000")
            if not listing_absent(listing, terminal, worker["pane"], worker["execution_host"], dispatch,
                                  require_identity=True, pane_identity=True):
                return False
        elif observe(orca, worker) != "exited":
            return False
        return accounts.reservations(seats.confirm_replacement, worker["request"], dispatch, host, terminal, time())
    except (OrcaError, OSError, StoreError, AccountsStoreError, AttributeError, TypeError):
        return False
