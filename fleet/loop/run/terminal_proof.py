from time import time

from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.orca.launch import listing_absent
from fleet.store import StoreError, seats
from fleet.store.accounts import AccountsStoreError


def terminal_listing(orca, worktree=None):
    scope = ("--worktree", f"path:{worktree}") if worktree else ()
    try:
        return orca.call("terminal", "list", *scope, "--limit", "1000")
    except OrcaError:
        return None


def terminal_gone(orca, worker, *, local_host=None):
    dispatch, host, terminal = worker["dispatch"], worker["host"], worker["terminal"]
    if not (dispatch and host and terminal):
        return False
    try:
        orca.show_terminal(terminal, timeout=10)
    except OrcaError as error:
        if error.code not in TERMINAL_GONE:
            return False
    else:
        return False
    listing = terminal_listing(orca, worker["worktree"])
    if listing is None:
        return False
    execution = worker["execution_host"] or ("local" if local_host and host == local_host else None)
    return listing_absent(listing, terminal, worker["pane"], execution, dispatch)


def settle_gone(orcas, down, accounts, worker, local_host):
    host = worker["host"]
    if host not in orcas or host in down:
        return False
    try:
        if not terminal_gone(orcas[host], worker, local_host=local_host):
            return False
        accounts.reservations(seats.confirm_replacement, worker["request"], worker["dispatch"], host,
                              worker["terminal"], time())
    except (OSError, StoreError, AccountsStoreError):
        return False
    return True
