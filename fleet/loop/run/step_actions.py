from functools import partial

from fleet.accounts import worker_limits
from fleet.loop.run import reviews, rounds
from fleet.loop.run.closed import check_closed
from fleet.loop.run.dispatch import dispatch_action
from fleet.loop.run.sweeps import check_sweep
from fleet.store import lease_activity, ticket_capacity
from fleet.store.parked import WAKING_STAGE


def filter_planned(check):
    states = check.states
    planned = [action for action in check.planned if action.issue not in check.parked_issues
               or action.kind in ("start", "release")
               or action.kind == "restart" and action.issue in check.answered]
    check.planned = [action for action in planned if action.issue not in states or action.kind == "release"
                     or action.kind != "start" and states[action.issue].state == "coding"
                     and check.leases_by_key[action.issue, action.role].stage != WAKING_STAGE] + check.planned_rounds


def close_tickets(check):
    loop = check.loop
    check.closed, outcomes = check_closed(check.project, check.rows, check.leases, check.planned, loop.jobs,
                                          loop.tracking, loop.orcas, loop._down, loop._closed_pending,
                                          loop._closed_pulls, loop.log, reasons=loop._cleanup_reasons,
                                          accounts=loop.machine["accounts"], rounds=check.states,
                                          check_store=loop.accounts, now=check.now)
    check.records += outcomes


def dispatch_planned(check):
    loop, project, states, now = check.loop, check.project, check.states, check.now
    for action in sorted(check.planned, key=lambda a: not ticket_capacity.deferred(states.get(a.issue))):
        if action.issue in check.switching or action.issue in check.closed:
            continue
        if action.kind == "start" and action.issue in check.held_starts:
            continue
        lease = check.leases_by_key.get((action.issue, action.role))
        if action.kind == "prompt" and check.moves.get((project.repository, action.issue, action.role)) == worker_limits.PROJECT:
            continue
        if (action.kind == "prompt" and action.role == "coder" and lease.session.dispatch in check.last_calls
                and lease_activity(lease.harness, now) == "idle"):
            continue
        record = {"repository": project.repository, "issue": action.issue, "role": action.role,
                  "kind": action.kind, "attempt": action.attempt, "tier": action.tier}
        round_state = states[action.issue] if action.kind in rounds.ROUND_KINDS else None
        dispatch = partial(dispatch_action, loop, project, action, check.infos[action.issue], lease, check.seats,
                           check.accounts, now, record, round_state,
                           check.parked.get(action.issue) if round_state else None, states)
        if action.kind == "review" and lease is None:
            check.fresh_reviews[action.issue] = record, dispatch
            continue
        check.records.append({**record, "state": dispatch()})


def settle_verdicts(check):
    check.records += reviews.settle_verdicts(check.loop, check.project, check.leases, check.states, check.pending,
                                             check.fresh_reviews, check.seats, check.tickets)


def sweep(check):
    loop = check.loop
    if check.project.work_dir:
        check.records.append(check_sweep(check.project, loop.tracking, loop._submit, loop._sweeps,
                                         loop._results_lock, check.now))
