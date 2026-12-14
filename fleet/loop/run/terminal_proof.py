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
        shown = orca.show_terminal(terminal, timeout=10)
    except OrcaError as error:
        if error.code not in TERMINAL_GONE:
            return False
    else:
        shown = shown.get("terminal") if isinstance(shown, dict) else None
        return None if isinstance(shown, dict) and shown.get("connected") is True else False
    listing = terminal_listing(orca, worker["worktree"])
    if not isinstance(listing, dict):
        return False
    execution = worker["execution_host"] or ("local" if local_host and host == local_host else None)

    def proves(rows):
        return listing_absent({**listing, "terminals": rows}, terminal, worker["pane"], execution, dispatch,
                              require_identity=True, pane_identity=True)

    rows = listing.get("terminals")
    if not isinstance(rows, list) or not proves([]):
        return False
    return True if proves(rows) else None


def settle_gone(orcas, down, accounts, worker, local_host):
    host = worker["host"]
    if host not in orcas or host in down:
        return False
    try:
        if not (proof := terminal_gone(orcas[host], worker, local_host=local_host)):
            return proof
        accounts.reservations(seats.confirm_replacement, worker["request"], worker["dispatch"], host,
                              worker["terminal"], time())
    except (OSError, StoreError, AccountsStoreError):
        return False
    return True
