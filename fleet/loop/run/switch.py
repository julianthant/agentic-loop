from fleet.accounts.pick import pick_seat
from fleet.accounts.usage import configured_usage
from fleet.loop.decide import DEAD_AGE, Action, held_or_nonwork
from fleet.loop.run import actions
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.restart import restart
from fleet.loop.run.seating import seatable
from fleet.store import Lease, LeaseSession, lease_activity
from fleet.store.parked import WAKING_STAGE


def switch_limited(loop, project, rows, leases, seats, accounts, now):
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
        account = next((a for a in accounts if a.key == actions.account_key(session)), None)
        life = lease_activity(lease.harness, now)
        reason = actions.switch_reason(loop.orcas[session.host], loop.accounts, lease, account, now, clock=loop.clock,
                                       dead=lease.exited or life == "dead"
                                       or (life is None and now - lease.updated_at >= DEAD_AGE))
        if reason:
            accounts[:] = configured_usage(loop.accounts, loop.machine, now=now)
            records.extend(_switch(loop, project, lease, info, reason, seats, accounts, now))
    return records


def _switch(loop, project, lease, info, reason, seats, accounts, now):
    session = lease.session
    action = Action("restart", lease.issue, "coder", lease.restarts + 1, session.tier)
    key = (project.repository, "restart", lease.issue, "coder", action.attempt)
    record = {"repository": project.repository, "issue": lease.issue, "role": "coder", "kind": "switch",
              "attempt": action.attempt, "tier": session.tier, "account": session.account}
    if (state := loop.jobs.state(key)) != "idle":
        return [{**record, "state": state}]
    if lease.stage == "Merging" and actions.pr_mid_merge(project.repository, info.branch):
        return [{**record, "state": "waiting: mid-merge"}]
    others = [seat for seat in seats if seat is not lease]
    free = [a for a in seatable(accounts, loop.machine) if a.key.host == session.host]
    pick = pick_seat(session.tier, info.kind, "coder", loop.machine["tiers"], free, others, now=now,
                     limits=loop.machine["limits"])
    if pick.route is None:
        return [{**record, "state": f"waiting: {reason}; " + "; ".join(pick.wait_reasons)}]
    seat = actions.Seat(session.host, pick.account.account, pick.route, session.tier)
    held = Lease(lease.issue, "coder", project.repository, "Coding", None,
                 LeaseSession("pending", "pending", seat.host, seat.account, seat.route, seat.tier),
                 0, now, now, None, 0)
    seats[:] = [*others, held]
    landed, failures = [], []

    def move(current):
        return restart(loop.orcas[session.host], loop.orcas[session.host], loop.accounts, project, info, seat,
                       action, lease, run=loop.run_id, machine=loop.machine,
                       log=("switched_account", f"from {session.account}: {reason}"),
                       tracking_url=loop.tracking.url if session.host != loop.local_host else None,
                       committed=landed.append)

    try:
        outcome = loop._admit(project, lease, move, recovery=True, carry_answers=False)
    except Exception as error:
        failures.append(f"{type(error).__name__}: {error}")
    else:
        if not landed:
            failures.append(outcome.removeprefix("skipped: "))
    if not landed:
        return [{**record, "state": f"failed: {failures[0]}"}]
    try:
        actions.record_switch(loop.accounts, project, lease, reason, seat, now, local=session.host == loop.local_host)
    except Exception as error:
        failures.append(f"{type(error).__name__}: {error}")
    for failure in failures:
        loop.log(f"fleet loop: {project.repository}#{lease.issue}: switched, then {failure}")
    return [{**record, "state": f"started: {reason}, to {seat.account}"},
            *({**record, "kind": "switch cleanup", "state": f"failed: {failure}"} for failure in failures)]
