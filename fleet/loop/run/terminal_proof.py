from enum import Enum
from time import time

from fleet.orca import OrcaError
from fleet.orca.failure import TERMINAL_GONE
from fleet.orca.launch import launched, listing_absent, local_execution_host
from fleet.store import StoreError, seats
from fleet.store.accounts import AccountsStoreError

STALE_HANDLE = "stale or ambiguous terminal handle"


class Verdict(Enum):
    GONE = "gone"
    LIVE = "live"
    UNKNOWN = "unknown"


def terminal_listing(orca, worktree=None):
    scope = ("--worktree", f"path:{worktree}") if worktree else ()
    try:
        return orca.call("terminal", "list", *scope, "--limit", "1000")
    except OrcaError as error:
        if worktree and error.code == "selector_not_found":
            return terminal_listing(orca)
        return None


def has_scope(worker, execution):
    return bool(worker.get("worktree") and worker.get("pane") and execution)


def scoped_absent(listing, worker, execution):
    return listing_absent(listing, worker["terminal"], worker["pane"], execution, None)


def launch_gone(orca, worker):
    execution = worker.get("execution_host")
    if not has_scope(worker, execution):
        return False
    return scoped_absent(terminal_listing(orca, worker["worktree"]), worker, execution)


def worker_verdict(orca, worker, *, local_host=None, strict=False):
    dispatch, host, terminal, pane = (worker.get(key) for key in ("dispatch", "host", "terminal", "pane"))
    if not (dispatch and host and terminal):
        return Verdict.UNKNOWN
    try:
        shown = orca.show_terminal(terminal, timeout=10)
    except OrcaError as error:
        stale = error.code in TERMINAL_GONE
        if not stale and (strict or error.code != "runtime_timeout"):
            return Verdict.UNKNOWN
    else:
        shown = shown.get("terminal") if isinstance(shown, dict) else None
        if isinstance(shown, dict) and shown.get("connected") is True:
            return Verdict.LIVE
        if strict and (not isinstance(shown, dict) or shown.get("connected") is not False):
            return Verdict.UNKNOWN
        stale = False
    listing = terminal_listing(orca, worker.get("worktree"))
    execution = worker.get("execution_host") or (local_host and local_execution_host(host, local_host))
    if strict:
        if has_scope(worker, execution) and listing_absent(listing, terminal, pane, execution, dispatch):
            return Verdict.GONE
        return Verdict.UNKNOWN
    if has_scope(worker, execution) and scoped_absent(listing, worker, execution):
        return Verdict.GONE
    if not stale or not isinstance(listing, dict) or not isinstance(listing.get("terminals"), list):
        return Verdict.UNKNOWN
    if listing["terminals"] and listing_absent(listing, terminal, pane, execution, dispatch,
                                               require_identity=True, pane_identity=True):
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


def recheckable(worker):
    return worker["uncertain"] is None or worker["uncertain"] == STALE_HANDLE and launched(worker["dispatch"])


def claim_close(accounts, key, worker, reason):
    return accounts.reservations(seats.blocked_attempt, key, worker["dispatch"], worker["host"], worker["terminal"],
                                 worker["uncertain"], reason)
