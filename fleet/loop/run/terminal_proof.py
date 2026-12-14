from enum import Enum
from time import time

from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.orca.launch import listing_absent, local_execution_host
from fleet.store import StoreError, seats
from fleet.store.accounts import AccountsStoreError


class Verdict(Enum):
    GONE = "gone"
    LIVE = "live"
    UNKNOWN = "unknown"


def terminal_listing(orca, worktree=None):
    scope = ("--worktree", f"path:{worktree}") if worktree else ()
    try:
        return orca.call("terminal", "list", *scope, "--limit", "1000")
    except OrcaError:
        return None


def worker_verdict(orca, worker, *, local_host=None):
    dispatch, host, terminal, pane = (worker.get(key) for key in ("dispatch", "host", "terminal", "pane"))
    if not (dispatch and host and terminal):
        return Verdict.UNKNOWN
    try:
        shown = orca.show_terminal(terminal, timeout=10)
    except OrcaError as error:
        if error.code not in TERMINAL_GONE:
            return Verdict.UNKNOWN
    else:
        shown = shown.get("terminal") if isinstance(shown, dict) else None
        return Verdict.LIVE if isinstance(shown, dict) and shown.get("connected") is True else Verdict.UNKNOWN
    listing = terminal_listing(orca, worker.get("worktree"))
    if not isinstance(listing, dict) or not isinstance(listing.get("terminals"), list) or not listing["terminals"]:
        return Verdict.UNKNOWN
    execution = worker.get("execution_host") or (local_host and local_execution_host(host, local_host))
    if listing_absent(listing, terminal, pane, execution, dispatch, require_identity=True, pane_identity=True):
        return Verdict.GONE
    return Verdict.UNKNOWN


def settle_gone(orcas, down, accounts, worker, local_host):
    host = worker["host"]
    if host not in orcas or host in down:
        return False
    try:
        if worker_verdict(orcas[host], worker, local_host=local_host) is not Verdict.GONE:
            return False
        accounts.reservations(seats.confirm_replacement, worker["request"], worker["dispatch"], host,
                              worker["terminal"], time())
    except (OSError, StoreError, AccountsStoreError):
        return False
    return True
