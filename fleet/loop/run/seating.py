"""Which seat a start or restart takes, keeping goal-first agents on the loop host."""

import secrets
from pathlib import Path

from fleet.accounts.pick import coder_split, pick_seat
from fleet.loop.run.actions import (Seat, claimed_seat, off_loop_host, request_key, saved_seat, worker_request,
                                    worker_start_key)
from fleet.loop.run.custody import restart_request_key
from fleet.store import open_project, seats as served


def seatable(accounts, machine):
    return [account for account in accounts if not off_loop_host(account.key.host, account.key.agent, machine)]


def reserved_claim(accounts, project, action, claim):
    """The claimed start reserved its Orca request: Orca may have started it, so only a replay of it may run."""
    key = worker_start_key(worker_request(accounts, request_key(project, action, claim=claim)))
    return accounts.check_state(key)["result"] is not None


def unreserved_off_host_claim(accounts, machine, project, action, seat):
    """A claimed seat a goal-first agent may not take, whose start reserved no Orca request: a decision, not a start.

    Replacing the claim automatically could race a paused start of it, so the orchestrator clears the claim instead.
    """
    return off_loop_host(seat.host, seat.route.split("/")[0], machine) and \
        not reserved_claim(accounts, project, action, seat.claim)


def dispatch_seat(store, machine, project, action, info, claim, accounts, seats, hosts, host, now, lease=None):
    """The claimed seat, else a free one on the project's reachable hosts; a state string when there is none."""
    seat = claimed_seat(info.agent, accounts, action.tier, machine["limits"]) if claim else None
    if claim and seat is None:
        return "needs a decision: the claimed account is no longer configured or allows no sessions"
    if seat is not None:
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
        if saved := saved_seat(store, restart_request_key(store, project, action, lease)):
            return saved
        with open_project(project.database) as project_store:
            override = project_store.reroute_route(lease.session.dispatch)
    free = [account for account in seatable(accounts, machine)
            if account.key.host in project.hosts and account.key.host in hosts]
    pick = pick_seat(action.tier, info.kind, "coder", machine["tiers"], free, seats, now=now,
                     limits=machine["limits"], host=host, override=override)
    if pick.route is None:
        return "waiting: " + "; ".join(pick.wait_reasons)
    token = secrets.token_hex(6) if action.kind == "start" else ""
    return Seat(pick.account.host, pick.account.account, pick.route, action.tier, token)


def coders(action, machine, leases, now, state):
    routes = machine["tiers"].get(action.tier, ())
    if action.kind not in {"start", "restart"} or state != "started" or len({r.split("/")[0] for r in routes}) < 2:
        return ""
    live = [lease for lease in leases if lease.exited_at is None]
    return "; coders " + ", ".join(f"{agent} {count}" for agent, count in coder_split(routes, live, now))


def fleet_leases(accounts, database, replacing=None):
    own = str(Path(database).resolve())
    leases = []
    for path in sorted({own, *accounts.reservations(served.served)}):
        if Path(path).is_file():
            with open_project(path) as store:
                leases += [lease for lease in store.list_leases()
                           if path != own or (lease.issue, lease.role) != replacing]
    return leases
