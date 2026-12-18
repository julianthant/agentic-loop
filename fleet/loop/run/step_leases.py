from functools import partial

from fleet.loop.decide import HOLD_LABELS, held_or_nonwork
from fleet.loop.run import board, moves, parking, rounds, tells, wait_clock
from fleet.loop.run.closed import needs_finish
from fleet.loop.run.dispatch import conflict_dispatches
from fleet.loop.run.release import idle_card_jobs
from fleet.store.parked import WAKING_STAGE


def maintain_parking(check):
    parking.maintain(check.loop, check.project, check.parked, check.states, check.now)


def run_wait_clock(check):
    wait_clock.check(check.loop, check.project, check.rows, check.tickets, check.states, check.active, check.now)


def reconcile_board(check):
    loop, project, rows, tickets, leases = check.loop, check.project, check.rows, check.tickets, check.leases
    check.leases_by_key = {(lease.issue, lease.role): lease for lease in leases}
    check.idle = idle_card_jobs(loop, project, rows, tickets, check.states, check.parked,
                                check.switching | {lease.issue for lease in leases})
    delegated = {record["issue"] for record in check.idle} | set(
        a.issue for a in check.planned if a.kind == "release" and HOLD_LABELS.isdisjoint(tickets[a.issue].labels))
    delegated.update(row["number"] for row in rows if row.get("state") == "closed" and needs_finish(row))
    board.reconcile(loop, project, rows, tickets, check.states, leases, delegated)


def open_conflict_dispatches(check):
    check.records, check.fresh_reviews = [], conflict_dispatches(
        check.loop, check.project, check.pending, check.infos, check.seats, check.accounts, check.now, check.parked)


def tend_leases(check):
    loop, project, tickets, infos, records = check.loop, check.project, check.tickets, check.infos, check.records
    for lease in check.leases:
        info = infos.get(lease.issue)
        if lease.stage == WAKING_STAGE or lease.issue in check.switching or info and (
                not tickets[lease.issue].open or held_or_nonwork(tickets[lease.issue])):
            continue
        round_state = check.states.get(lease.issue)
        if lease.role == "coder" and info and round_state and round_state.state == "coding":
            work = (partial(rounds.reconcile_card, loop.tracking, project, lease.issue, lease.session)
                    if rounds.card_updates(tickets[lease.issue], info, lease) else None)
        elif lease.role == "coder" and info and info.status == "Todo":
            work = partial(loop.tracking.write_card, project.repository, lease.issue, "agent", lease.session.route)
        else:
            work = None
        if work is not None:
            key = (project.repository, "card", lease.issue, "coder", lease.restarts)
            records.append({"repository": project.repository, "issue": lease.issue, "role": "coder",
                            "kind": "card", "attempt": lease.restarts, "tier": lease.session.tier,
                            "state": loop._submit(key, work)})
        if info and lease.role != "advisor" and (reason := check.moves.get((lease.repository, lease.issue, lease.role))):
            records.append(moves.move(loop, project, lease, info, reason, check.seats, check.accounts, check.now))
        if info and (reason := check.last_calls.get(lease.session.dispatch)) and (
                lease.repository, lease.issue, lease.role) not in check.moves:
            records.append(tells.last_call(loop, project, lease, reason))
