from functools import partial

from fleet.loop.run import actions, rounds, tells
from fleet.loop.run.harness import interrupt, restart_unless_live
from fleet.loop.run.inputs import unknown_tier
from fleet.loop.run.restart import restart
from fleet.loop.run.seating import coders, dispatch_seat
from fleet.store import Lease, LeaseSession


def dispatch_action(loop, project, action, info, lease, seats, accounts, now, record, round_state=None):
    key = (project.repository, action.kind, action.issue, action.role, action.attempt)
    if action.kind in {"start", "ci_retry"} and (reason := unknown_tier(action.tier, loop.machine["tiers"])):
        return f"waiting: {reason}"
    down = loop._down()
    claim = actions.read_claim(info.agent) if action.kind == "start" else None
    host = round_state.host if round_state else lease.session.host if lease else None
    if claim:
        host = claim[1]
    if host and (host in down or host not in loop.orcas or host not in project.hosts):
        return "skipped: host down" if action.kind == "prompt" else "waiting: host down"
    if (state := loop.jobs.state(key)) != "idle":
        return state
    if action.kind == "release":
        restart_key = (project.repository, "restart", lease.issue, lease.role, lease.restarts + 1)
        if loop.jobs.state(restart_key) == "running":
            return "waiting: restart in progress"
        return loop._submit(key, partial(loop._release, project, lease, loop.machine["accounts"]))
    if action.kind == "prompt":
        return loop._submit(key, partial(loop._admit, project, lease,
                                         lambda current: tells.prompt(loop.orcas[host], project, action, current)))
    if action.kind == "interrupt":
        return loop._submit(key, partial(loop._admit, project, lease, lambda _: interrupt(
            loop.orcas[host], project, lease, loop.clock, loop.machine["accounts"])))
    saved = actions.saved_seat(loop.accounts, rounds.request_key(round_state)) if round_state else None
    seat = saved or dispatch_seat(loop.accounts, loop.machine, project, action, info, claim, accounts, seats,
                                  loop.orcas.keys() - down, host, now, lease)
    if isinstance(seat, str):
        return seat
    if seat.host in down:
        return "waiting: host down"
    held = Lease(action.issue, "coder", project.repository, "Coding", None,
                 LeaseSession("pending", "pending", seat.host, seat.account, seat.route, seat.tier),
                 0, now, now, None, 0)
    seats.append(held)
    loop._in_flight[key] = held
    if round_state:
        return loop._submit(key, partial(rounds.start, loop, project, info, seat, action, round_state))
    orca = loop.orcas[seat.host]
    if action.kind == "start":
        return loop._submit(key, partial(actions.start, loop.tracking, orca, loop.accounts, project, info, seat, action,
                                         run=loop.run_id, machine=loop.machine))
    work = partial(restart, orca, loop.orcas[host], loop.accounts, project, info, seat, action,
                   run=loop.run_id, machine=loop.machine,
                   tracking_url=loop.tracking.url if host != loop.local_host else None)
    started = "started" + coders(action, loop.machine, loop._live, now, "started")

    def run_restart():
        outcome = restart_unless_live(loop.orcas[host], project, lease, loop.accounts, loop.clock, work,
                                      loop.machine["accounts"], partial(loop._admit, recovery=True))
        return started if isinstance(outcome, LeaseSession) else outcome

    return "queued" if loop.jobs.submit(key, run_restart, report=record) else loop.jobs.state(key)
