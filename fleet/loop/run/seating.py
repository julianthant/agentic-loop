import secrets
from dataclasses import dataclass
from pathlib import Path
from time import time

from fleet.accounts.pick import pick_seat
from fleet.loop.run.actions import (Seat, claimed_seat, off_loop_host, request_key, saved_seat, worker_request,
                                    worker_start_key)
from fleet.loop.run.custody import restart_request_key
from fleet.store import open_project, seats as served


@dataclass(frozen=True)
class PickedSeat(Seat):
    split: tuple = ()
    fill: str = ""


def remember_pick(accounts, request, seat, pick):
    picked = PickedSeat(**vars(seat), split=pick.split, fill=pick.fill or "")
    accounts.record_check(f"seat_receipt:{request}", {
        "checked_at": time(), "host": seat.host, "account": seat.account, "route": seat.route,
        "split": picked.split, "fill": picked.fill})
    return picked


def recall_pick(accounts, request, seat):
    saved = accounts.check_state(f"seat_receipt:{request}")["result"]
    if not saved or (saved["host"], saved["account"], saved["route"]) != (seat.host, seat.account, seat.route):
        return seat
    return PickedSeat(**vars(seat), split=tuple(map(tuple, saved["split"])), fill=saved["fill"])


def seatable(accounts, machine):
    return [account for account in accounts if not off_loop_host(account.key.host, account.key.agent, machine)]


def reserved_claim(accounts, project, action, claim):
    key = worker_start_key(worker_request(accounts, request_key(project, action, claim=claim)))
    return accounts.check_state(key)["result"] is not None


def unreserved_off_host_claim(accounts, machine, project, action, seat):
    return off_loop_host(seat.host, seat.route.split("/")[0], machine) and \
        not reserved_claim(accounts, project, action, seat.claim)


def dispatch_seat(store, machine, project, action, info, claim, accounts, seats, hosts, host, now, lease=None):
    seat = claimed_seat(info.agent, accounts, action.tier, machine["limits"]) if claim else None
    if claim and seat is None:
        return "needs a decision: the claimed account is no longer configured or allows no sessions"
    if seat is not None:
        seat = recall_pick(store, request_key(project, action, claim=seat.claim), seat)
        if unreserved_off_host_claim(store, machine, project, action, seat):
            return f"needs a decision: the claim is on {seat.host}, off the loop host, where a goal-first agent cannot start"
        if reserved_claim(store, project, action, seat.claim):
            return seat
        claimed = [account for account in accounts if (account.key.host, account.key.agent, account.key.account)
                   == (seat.host, seat.route.split("/")[0], seat.account)]
        pick = pick_seat(action.tier, info.kind, "coder", machine["tiers"], claimed, seats, now=now,
                         limits=machine["limits"], override=seat.route)
        return seat if pick.route is not None else "waiting: the claimed seat: " + "; ".join(pick.wait_reasons)
    override = None
    if action.kind == "restart" and lease is not None:
        request = restart_request_key(store, project, action, lease)
        if saved := saved_seat(store, request):
            return recall_pick(store, request, saved)
        with open_project(project.database) as project_store:
            override = project_store.reroute_route(lease.session.dispatch)
    free = [account for account in seatable(accounts, machine)
            if account.key.host in project.hosts and account.key.host in hosts]
    pick = pick_seat(action.tier, info.kind, "coder", machine["tiers"], free, seats, now=now,
                     limits=machine["limits"], host=host, override=override, split=machine.get("split"))
    if pick.route is None:
        return "waiting: " + "; ".join(pick.wait_reasons)
    token = secrets.token_hex(6) if action.kind == "start" else ""
    seat = Seat(pick.account.host, pick.account.account, pick.route, action.tier, token)
    if action.kind == "start":
        return remember_pick(store, request_key(project, action, claim=token), seat, pick)
    if action.kind == "restart" and lease is not None:
        return remember_pick(store, restart_request_key(store, project, action, lease), seat, pick)
    return seat


def coders(action, state, seat):
    if action.kind not in {"start", "restart"} or state != "started" or not isinstance(seat, PickedSeat):
        return ""
    loads = ", ".join(f"{agent} {load}" for agent, load in seat.split)
    receipt = f"; coders {loads}" if len(seat.split) > 1 else ""
    return receipt + (f"; filling {seat.fill}" if seat.fill else "")


def fleet_leases(accounts, database, replacing=None):
    own = str(Path(database).resolve())
    leases = []
    for path in sorted({own, *accounts.reservations(served.served)}):
        if Path(path).is_file():
            with open_project(path) as store:
                leases += [lease for lease in store.list_leases()
                           if path != own or (lease.issue, lease.role) != replacing]
    return leases
