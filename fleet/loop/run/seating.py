import hashlib
import secrets
from dataclasses import dataclass, replace
from pathlib import Path

from fleet.accounts.pick import coder_split, pick_seat, zero_sessions
from fleet.loop.run.custody import restart_request_key, saved_intent, worker_request, worker_start_key
from fleet.store import open_project, seats as served


@dataclass(frozen=True)
class Seat:
    host: str
    account: str
    route: str
    tier: str
    claim: str = ""
    same_model_fallback: bool = False
    receipt: tuple = ()


def account_tag(account):
    return hashlib.sha256(account.encode()).hexdigest()[:6]


def claim_text(seat):
    return f"claim {seat.claim} {seat.host} {seat.route} {account_tag(seat.account)}"


def read_claim(agent):
    words = (agent or "").split()
    return tuple(words[1:]) if len(words) == 5 and words[0] == "claim" else None


def claimed_seat(agent, accounts, tier, limits):
    if (claim := read_claim(agent)) is None:
        return None
    token, host, route, tag = claim
    for account in accounts:
        if (account.key.host, account.key.agent) == (host, route.split("/")[0]) and \
                account_tag(account.key.account) == tag:
            if zero_sessions(limits.get(account.key.account, {}), route):
                return None
            return Seat(host, account.key.account, route, tier, token)
    return None


def request_key(project, action, *, claim):
    return f"fleet:{project.repository}#{action.issue}:{action.role}:claim-{claim}"


def saved_seat(accounts, request):
    saved = saved_intent(accounts, request)
    return saved and Seat(saved["host"], saved["account"], saved["route"], saved["tier"],
                          same_model_fallback=saved.get("same_model_fallback", False), receipt=saved.get("receipt", ()))


def off_loop_host(host, agent, machine):
    return agent in machine.get("goal_first", ()) and host != machine["accounts"].get("local_host", "local")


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
    loads = coder_split(machine["tiers"].get(action.tier, ()), seats, now, machine.get("split"))
    if seat is not None:
        saved = saved_seat(store, request_key(project, action, claim=seat.claim))
        if not saved and off_loop_host(seat.host, seat.route.split("/")[0], machine):
            return f"needs a decision: the claim is on {seat.host}, off the loop host, where a goal-first agent cannot start"
        claimed = [account for account in accounts if (account.key.host, account.key.agent, account.key.account)
                   == (seat.host, seat.route.split("/")[0], seat.account)]
        pick = pick_seat(action.tier, info.kind, "coder", machine["tiers"], claimed, seats, now=now,
                         limits=machine["limits"], override=seat.route)
        wait = "; ".join(pick.wait_reasons)
        reason = wait.removeprefix(f"{seat.route}: ")
        quota = reason in {"quota hold", "quota exhausted"} or reason.startswith(f"{seat.account}: one session at ")
        if saved and not quota:
            return replace(seat, receipt=saved.receipt or (loads, None))
        if pick.route is not None:
            return replace(seat, receipt=(loads, pick.fill))
        if not quota or saved or lease is not None or action.kind != "start":
            return "waiting: the claimed seat: " + wait
        host = None
    override = None
    if action.kind == "restart" and lease is not None:
        if saved := saved_seat(store, restart_request_key(store, project, action, lease)):
            return replace(saved, receipt=saved.receipt or (loads, None))
        with open_project(project.database) as project_store:
            override = project_store.reroute_route(lease.session.dispatch)
    free = [account for account in seatable(accounts, machine)
            if account.key.host in project.hosts and account.key.host in hosts]
    pick = pick_seat(action.tier, info.kind, "coder", machine["tiers"], free, seats, now=now,
                     limits=machine["limits"], host=host, override=override, split=machine.get("split"))
    if pick.route is None:
        return "waiting: " + "; ".join(pick.wait_reasons)
    token = secrets.token_hex(6) if action.kind == "start" else ""
    return Seat(pick.account.host, pick.account.account, pick.route, action.tier, token,
                receipt=(loads, pick.fill))


def coders(action, state, seat):
    if action.kind not in {"start", "restart"} or state != "started" or not getattr(seat, "receipt", ()):
        return ""
    split, fill = seat.receipt
    loads = ", ".join(f"{agent} {load}" for agent, load in split)
    return f"; coders {loads}" + (f"; filling {fill}" if fill else "")


def fleet_leases(accounts, database, replacing=None):
    own = str(Path(database).resolve())
    leases = []
    for path in sorted({own, *accounts.reservations(served.served)}):
        if Path(path).is_file():
            with open_project(path) as store:
                leases += [lease for lease in store.list_leases()
                           if path != own or (lease.issue, lease.role) != replacing]
    return leases
