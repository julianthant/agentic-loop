import json
from enum import Enum
from time import time

from fleet.loop.run.terminal_proof import Verdict, terminal_listing, worker_verdict
from fleet.orca import OrcaError
from fleet.orca.launch import names_pane
from fleet.store import seats

STOPPED_FLAG = "--stopped"


class Step(Enum):
    CONFIRM = "confirm"
    LIVE = "live"
    UNPROVEN = "unproven"


class HeldStopRefused(Exception):
    pass


def hold_step(verdict, stopped, listed):
    if verdict is Verdict.GONE:
        return Step.CONFIRM
    if verdict is Verdict.LIVE or listed:
        return Step.LIVE
    return Step.CONFIRM if stopped else Step.UNPROVEN


def still_listed(orca, worker):
    listing = terminal_listing(orca, worker.get("worktree"))
    rows = listing.get("terminals") if isinstance(listing, dict) else None
    return isinstance(rows, list) and any(isinstance(row, dict) and names_pane(row, worker["terminal"], worker.get("pane"))
                                          for row in rows)


def lease_holds(holds, lease):
    session = lease.session
    identity = session.dispatch, session.host, session.terminal, lease.role
    return [tuple(hold) for hold in holds
            if len(hold) == 8 and (hold[3], hold[5], hold[6], json.loads(hold[7])[2]) == identity]


def settle_held(orca, accounts, database, lease, holds, *, local_host, stopped):
    saved = lease_holds(holds, lease)
    if not saved:
        return False
    session = lease.session
    if accounts.reservations(seats.verified_exit, session.dispatch, session.host, session.terminal):
        return True
    current = [row for row in accounts.reservations(seats.release_targets, database, lease.issue) if row in saved]
    if not current:
        return False
    worker = next(iter(accounts.reservations(seats.replacements, current[0][0])), None)
    try:
        verdict = worker_verdict(orca, worker, local_host=local_host) if worker else Verdict.UNKNOWN
        listed = verdict is Verdict.UNKNOWN and bool(worker) and still_listed(orca, worker)
    except (OrcaError, OSError):
        verdict, listed = Verdict.UNKNOWN, False
    step = hold_step(verdict, stopped, listed)
    if step is Step.LIVE:
        raise HeldStopRefused(f"#{lease.issue}: the old {lease.role} {session.dispatch} is still open in Orca; "
                              "close its terminal, then run fleet release again")
    if step is Step.UNPROVEN:
        raise HeldStopRefused(f"#{lease.issue}: Orca cannot prove the old {lease.role} {session.dispatch} stopped; "
                              f"confirm its terminal is closed and rerun with {STOPPED_FLAG}")
    for row in current:
        accounts.reservations(seats.confirm_replacement, row[0], session.dispatch, session.host, session.terminal,
                              time())
    return True
