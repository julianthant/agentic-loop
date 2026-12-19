from dataclasses import dataclass, replace
from functools import partial

from fleet.accounts.pick import pick_seat, unserved_reason
from fleet.accounts.usage import configured_usage
from fleet.loop.decide import DEAD_AGE, Action, held_or_nonwork
from fleet.loop.decide.model_drift import drifted
from fleet.loop.run import actions
from fleet.loop.run.custody import restart_request_key
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.release import stop_blocked_worker
from fleet.loop.run.restart import restart
from fleet.loop.run.seating import seatable
from fleet.store import Lease, LeaseSession, lease_activity, open_project
from fleet.store.accounts import BLOCKED_AT_PROMPT
from fleet.store.parked import WAKING_STAGE

LAST_CALL_IDLE_SECONDS = 5 * 60


@dataclass
class Switch:
    lease: Lease
    key: tuple
    request: str
    destination: actions.Seat
    reason: str
    queued_at: float
    kind: str
    successor: LeaseSession | None = None


def switch_seats(loop, seats):
    if not loop._switches:
        return seats
    occupied = list(seats)
    for switch in loop._switches.values():
        lease = switch.lease
        running = loop.jobs.state(switch.key) == "running"
        if successor := switch.successor:
            incumbent = next((seat for seat in occupied if seat.session == lease.session), None)
            occupied = [seat for seat in occupied if seat.session != successor and seat is not incumbent]
            if incumbent is not None:
                occupied.append(incumbent)
            occupied.append(replace(lease, session=successor, harness=None, updated_at=switch.queued_at))
            continue
        destination = switch.destination if running else actions.saved_seat(loop.accounts, switch.request)
        if destination is not None:
            pending = LeaseSession("pending", "pending", destination.host, destination.account,
                                   destination.route, destination.tier)
            occupied.append(replace(lease, session=pending, harness=None, started_at=switch.queued_at,
                                    updated_at=switch.queued_at))
    return occupied


def switch_limited(loop, project, rows, leases, seats, accounts, now, *, last_calls):
    live = {lease.issue: lease.session for lease in leases if lease.role == "coder"}
    for slot, switch in list(loop._switches.items()):
        if slot[0] == project.repository and live.get(slot[1]) != switch.lease.session:
            del loop._switches[slot]
    if loop.paused:
        return []
    entries = {}
    for row in rows:
        ticket, info = read_ticket(row, loop.machine["tiers"])
        entries[ticket.issue] = (ticket, info)
    records = []
    for lease in leases:
        ticket, info = entries.get(lease.issue, (None, None))
        session = lease.session
        if (lease.role != "coder" or lease.stage == WAKING_STAGE or ticket is None or not ticket.open
                or held_or_nonwork(ticket) or loop._held(lease)
                or session.host in loop._down() or session.host not in loop.orcas or session.host not in project.hosts):
            continue
        slot = (project.repository, lease.issue)
        previous = loop._switches.get(slot)
        if previous and (previous.successor or loop.jobs.state(previous.key) == "running"):
            records.append(_record(project, lease, previous.kind) | {"state": "queued"})
            continue
        account = next((a for a in accounts if a.key == actions.account_key(session)), None)
        life = lease_activity(lease.harness, now)
        reason = actions.switch_reason(loop.orcas[session.host], loop.accounts, lease, account, now, clock=loop.clock,
                                       dead=lease.exited or life == "dead"
                                       or (life is None and now - lease.updated_at >= DEAD_AGE),
                                       terminated=lease.exited or life == "dead",
                                       recheck=partial(_startup_candidate, project, loop.accounts))
        if not reason and account and (models := drifted(lease, now)) and models[0] in account.unserved_models:
            reason = unserved_reason(session.route)
        saved = actions.saved_seat(loop.accounts, previous.request) if previous else None
        kind = "switch"
        sent_at = loop._last_calls.get(session.dispatch)
        if saved and reason != BLOCKED_AT_PROMPT:
            kind = previous.kind
            reason = previous.reason if kind == "move" else reason or previous.reason
        elif (reason != BLOCKED_AT_PROMPT and session.dispatch in last_calls and life == "idle" and sent_at is not None
              and now - max(sent_at, lease.harness["turn"]["at"]) >= LAST_CALL_IDLE_SECONDS):
            with open_project(project.database) as store:
                state = store.ticket_round(project.repository, lease.issue)
            if state is None or state.state == "coding":
                reason, kind = "idle after last call", "move"
        if reason or saved:
            accounts[:] = configured_usage(loop.accounts, loop.machine, now=now)
            records.append(_queue(loop, project, lease, info, reason, seats, accounts, now, kind))
        else:
            loop._switches.pop(slot, None)
    return records


def _startup_candidate(project, accounts, lease):
    action = Action("restart", lease.issue, "coder", lease.restarts + 1, lease.session.tier)
    if actions.saved_seat(accounts, restart_request_key(accounts, project, action, lease)):
        return None
    with open_project(project.database) as store:
        return next((row for row in store.list_leases() if (row.issue, row.role) == (lease.issue, lease.role)), None)


def _record(project, lease, kind):
    return {"repository": project.repository, "issue": lease.issue, "role": "coder", "kind": kind,
            "attempt": lease.restarts + 1, "tier": lease.session.tier, "account": lease.session.account}


def _queue(loop, project, lease, info, reason, seats, accounts, now, kind):
    session = lease.session
    action = Action("restart", lease.issue, "coder", lease.restarts + 1, session.tier)
    key = (project.repository, "restart", lease.issue, "coder", action.attempt)
    record = _record(project, lease, kind)
    if loop.jobs.state(key) != "idle":
        return record | {"state": "queued"}
    request = restart_request_key(loop.accounts, project, action, lease)
    seat = actions.saved_seat(loop.accounts, request)
    blocked = reason == BLOCKED_AT_PROMPT
    current = actions.account_key(session)
    if blocked and seat and actions.account_key(seat).agent == current.agent:
        return record | {"state": f"waiting: {reason}; a replacement is already reserved on {current.agent}"}
    if seat is None:
        others = [other for other in switch_seats(loop, seats) if other is not lease]
        down = loop._down()

        def eligible(a):
            if not blocked:
                return a.key.host == session.host and (kind != "move" or a.key != current)
            return (a.key.host in project.hosts and a.key.host in loop.orcas and a.key.host not in down
                    and a.key.agent != current.agent)

        free = [a for a in seatable(accounts, loop.machine) if eligible(a)]
        choose = partial(pick_seat, session.tier, info.kind, "coder", loop.machine["tiers"], free, others, now=now,
                         limits=loop.machine["limits"], split=loop.machine.get("split"))
        pick = choose(host=session.host)
        if blocked and pick.route is None:
            pick = choose()
        if pick.route is None:
            if blocked and not lease.exited:
                def stop():
                    return loop._admit(project, lease, partial(stop_blocked_worker, loop, project),
                                       recovery=True, carry_answers=False)

                loop.jobs.submit(key, stop, report=record | {"kind": "startup stop"})
            return record | {"state": f"waiting: {reason}; " + "; ".join(pick.wait_reasons)}
        seat = actions.Seat(pick.account.host, pick.account.account, pick.route, session.tier)
    if seat.host in loop._down() or seat.host not in loop.orcas or seat.host not in project.hosts:
        return record | {"state": "waiting: host down"}
    switch = Switch(lease, key, request, seat, reason, now, kind)
    loop._switches[(project.repository, lease.issue)] = switch
    loop.jobs.submit(key, partial(_switch, loop, project, info, action, switch, record, now), report=record)
    return record | {"state": "queued"}


def _switch(loop, project, info, action, switch, record, now):
    lease, seat, reason = switch.lease, switch.destination, switch.reason
    old = lease.session

    def cleanup(failure):
        loop.jobs.publish(record | {"kind": "switch cleanup", "state": f"failed: {failure}"})

    def committed(session):
        switch.successor = session
        loop.jobs.publish(record | {"state": f"started: {reason}, to {session.account}"})
        try:
            actions.record_switch(loop.accounts, project, lease, reason, session, now, local=old.host == loop.local_host)
        except Exception as error:
            cleanup(f"{type(error).__name__}: {error}")

    def move(current):
        if reason == BLOCKED_AT_PROMPT and (outcome := stop_blocked_worker(loop, project, current)):
            return outcome
        down = loop._down()
        return restart(loop.orcas[seat.host], loop.orcas[old.host], loop.accounts, project, info, seat,
                       action, current, tracking=loop.tracking, run=loop.run_id, machine=loop.machine,
                       log=("switched_account", f"from {old.account}: {reason}"),
                       tracking_url=loop.tracking.url if seat.host != loop.local_host else None,
                       committed=committed, cleanup_failed=cleanup,
                       automatic=True, orcas={h: loop.orcas[h] for h in project.hosts if h in loop.orcas and h not in down},
                       require_idle=switch.kind == "move" and not actions.saved_seat(loop.accounts, switch.request))

    if lease.stage == "Merging" and actions.pr_mid_merge(project.repository, info.branch):
        return "waiting: mid-merge"
    try:
        outcome = loop._admit(project, lease, move, recovery=True, carry_answers=False)
    except Exception as error:
        if switch.successor is None:
            raise
        cleanup(f"{type(error).__name__}: {error}")
    else:
        if switch.successor is None:
            if (switch.kind == "move" or reason == BLOCKED_AT_PROMPT) and outcome.startswith(("skipped: ", "failed: ")):
                return outcome
            return f"failed: {outcome.removeprefix('skipped: ')}"
    return None
