from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import trusted
from fleet.loop.run import rounds
from fleet.loop.run.custody import (LAUNCH_HOLD_SECONDS, gone, note_worker_refusal, quiet_hosts, recover_start,
                                    stop_confirmed, stop_reserved_worker, worker_request, worker_start_key)
from fleet.orca import OrcaError
from fleet.store import open_project, seats
from fleet.store.verdicts import legacy_verdicts

CLEAR = "clear"
PENDING = "pending"
UNKNOWN = "unknown"


def settle(loop, project, state, occupant):
    issue = state.issue
    hold = (project.repository, issue, "reviewer")
    with open_project(project.database) as store:
        attempt = store.review_attempt(issue)
        leases = [lease for lease in store.list_leases() if lease.issue == issue]
        answered = (issue, "reviewer") in store.answered_leases()
        current = store.ticket_round(project.repository, issue)
    if current != state or state.state != "reviewing":
        return "waiting: round or lease changed"
    dead = rounds.dead_reviewer(state, leases, loop.clock(), answered)
    if leases and not dead:
        loop.launch_holds.pop(hold, None)
        return "waiting: reviewer lease is live"
    starting = attempt if attempt and attempt.phase == "starting" else None
    requests = list(dict.fromkeys(([starting.request] if starting else [])
                                  + [rounds.request_key(state, dead and dead.session.dispatch)]))
    launches = [launch_custody(loop, state, request) for request in requests]
    if PENDING in launches:
        return "waiting: reviewer launch unconfirmed"
    incumbent = dead.session.dispatch if dead else starting and starting.expected
    if UNKNOWN in launches or not incumbent_exited(loop, dead, incumbent, occupant):
        loop.launch_holds[hold] = {
            "repository": project.repository, "issue": issue, "tier": state.tier, "condition": "review-start",
            "at": loop.launch_holds.get(hold, {}).get("at", loop.clock()),
            "reason": f"reviewer for {state.head_sha[:7]} waits: exit of {incumbent or 'its last launch'} "
                      f"is unproven for request {requests[0]}"}
        return "waiting: reviewer exit unconfirmed"
    if starting:
        release(project, issue, starting.request, settled=True)
    loop.launch_holds.pop(hold, None)
    return CLEAR


def incumbent_exited(loop, dead, dispatch, occupant):
    if not dispatch:
        return True
    known = loop.accounts.reservations(seats.stop_evidence, dispatch)
    host, terminal = (dead.session.host, dead.session.terminal) if dead else (known.get("host"), known.get("terminal"))
    if not (host and terminal):
        return False
    if loop.accounts.reservations(seats.verified_exit, dispatch, host, terminal):
        return True
    if host in loop._down() or (orca := loop.orcas.get(host)) is None:
        return False
    if gone(orca, dispatch, known | {"terminal": terminal}):
        return True
    try:
        return stop_confirmed(orca, loop.accounts, dispatch, terminal, owner=occupant)
    except OrcaError:
        return False


def launch_custody(loop, state, request):
    issued = worker_request(loop.accounts, request)
    key = worker_start_key(issued)
    saved = loop.accounts.check_state(key)["result"]
    if not saved:
        return CLEAR
    host = saved["host"]
    if host in loop._down() or (orca := loop.orcas.get(host)) is None:
        return UNKNOWN
    worker = loop.accounts.reservations(seats.replacement_worker, key)
    if worker and worker["exited_at"] is not None:
        note_worker_refusal(loop.accounts, request, issued, dispatch=worker["dispatch"])
        return CLEAR
    if worker is None:
        if loop.clock() - saved["checked_at"] < LAUNCH_HOLD_SECONDS:
            return PENDING
        result = recover_start(orca, loop.accounts, request, issued, saved, state.worktree,
                               f"#{state.issue} reviewer", quiet=host in quiet_hosts(loop, loop.clock()))
        if result.status == "uncertain":
            return UNKNOWN
        if result.status == "gone":
            note_worker_refusal(loop.accounts, request, issued)
            return CLEAR
        worker = result.worker
        loop.accounts.reservations(seats.note_dispatch, key, worker["dispatch"], terminal=worker["terminal"], host=host,
                                   worktree=state.worktree, pane=worker.get("pane"),
                                   execution_host=worker.get("execution_host") or saved.get("execution_host"))
    try:
        return CLEAR if stop_reserved_worker(orca, loop.accounts, request, worker["dispatch"], worker["terminal"]) \
            else UNKNOWN
    except OrcaError:
        return UNKNOWN


def release(project, issue, request, *, settled=False):
    with open_project(project.database) as store:
        store.release_attempt(issue, request, settled=settled)
        if settled:
            store.cancel_replacement(request)


def stop_start(loop, project, orca, issue, request, dispatch, terminal):
    with open_project(project.database) as store:
        if not store.stop_attempt(issue, request, dispatch):
            return
    if stop_reserved_worker(orca, loop.accounts, request, dispatch, terminal):
        release(project, issue, request, settled=True)


def has_verdict(store, state, fresh):
    return bool(store.canonical_verdict(*state.key, state.head_sha)
                or legacy_verdicts(trusted(fresh.get("comments") or []), state.head_sha))


def skipped_review(state, ticket, leased):
    if state.blocked:
        return state.blocked
    if state.issue in leased:
        return "ticket still leased"
    if not ticket or not ticket.open:
        return "ticket unavailable or closed"
    if held_or_nonwork(ticket):
        return "ticket held or not a work item"
    if ticket.open_blockers:
        return "blocked by " + ", ".join(f"#{number}" for number in ticket.open_blockers)
    if not state.coder_route:
        return "no recorded author for the reviewed head"
    return "ticket changing seats or closing"
