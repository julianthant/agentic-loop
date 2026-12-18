from functools import partial

from fleet.loop.issue import decision_issue
from fleet.loop.run import actions, execution, landing_tracking, parked_wait, parking, settlement
from fleet.loop.run._dependency_wait import blockers
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.conflicts import conflict_notes, conflicted
from fleet.loop.run.custody import (conflict_launch, note_worker_refusal, replacement_lock,
                                    stop_confirmed, stop_reserved_worker, track_launch_hold, worker_request)
from fleet.loop.run.dependency_resume import RESUME, fresh_blocker_state, hold_resume, ticket_refusal
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.round_cards import reconcile_card
from fleet.orca import OrcaError
from fleet.store import open_project, ticket_capacity
from fleet.store.tickets import moved


def request_key(state, replacing=None):
    target = f"fleet:{state.repository}#{state.issue}"
    if state.state == "coding" and state.blocked:
        return f"{target}:resume:{state.dispatch}:{state.updated_at}"
    if state.state in ("ci_green", "reviewing"):
        after = f":after:{replacing}" if replacing else ""
        return f"{target}:loop-review:{state.head_sha}:{state.fix_rounds}{after}"
    if state.state == "landing_retry":
        return f"{target}:landing:{state.dispatch}:{state.head_sha}:{state.updated_at}"
    if state.state == "fix":
        return f"{target}:fix-round:{state.dispatch}:{state.head_sha}:{state.fix_rounds}"
    return f"{target}:ci-retry:{state.dispatch}:{state.head_sha}:{state.ci_rounds}"


def start(loop, project, seat, action, state, parked=None):
    resume = action.kind == RESUME
    held = partial(hold_resume, loop, state) if resume else lambda reason: None
    repo, issue = state.key
    evidence = {ref: fresh_blocker_state(loop, ref) for ref in sorted(blockers(state))} if resume and not ticket_capacity.deferred(state) and not parked_wait.clocked(state) else None
    ticket, current_info = read_ticket(row := decision_issue(loop.tracking, repo, issue), loop.machine["tiers"])
    if current_info.plan:
        landing_tracking.verify_group(loop.tracking, repo, row, current_info.plan)
    if reason := ticket_refusal(ticket, current_info, state, evidence):
        return held(reason)
    with open_project(project.database) as store:
        if resume and ticket_capacity.deferred(state) and not execution.resume_allowed(store, state.issue):
            return held("the ticket is not selected for execution")
        if not store.match_unleased_round(state):
            return held("the round changed or gained a lease before the resume")
        if not current_head(store, state):
            return held("the task branch head moved")
        if (state := parking.prepare_dispatch(loop, store, state, current_info.gate, row)) is None:
            return held("the gate round is not ready to dispatch")
        if resume:
            loop.resume_holds.pop(state.key, None)
            with replacement_lock(project.database, issue, "coder"):
                if not stop_confirmed(loop.orcas[state.host], loop.accounts, state.dispatch, state.terminal, host=state.host, owner=None):
                    raise OrcaError("waiting for the coder that parked on a dependency to stop")
    request = request_key(state)
    if conflicted(state):
        kind, found = conflict_launch(loop, project, state, request)
        track_launch_hold(loop, kind, request, (repo, issue), state.tier)
        if kind == "accepted":
            if found:
                reconcile_card(loop.tracking, project, issue, found)
            return "recovered" if found else "waiting: the recovered launch was not leased"
        notes = conflict_notes(loop, project, state)
        with open_project(project.database) as store:
            if kind == "unresolved":
                return "waiting: the launch receipt does not prove the coder is unissued"
            if notes is None:
                if kind == "unissued":
                    note_worker_refusal(loop.accounts, request, worker_request(loop.accounts, request))
                store.retire_round_conflict(state)
                return "waiting: no open pull request into the base still conflicts"
            if (state := store.refresh_round_notes(state, notes)) is None:
                return
    if parked is not None:
        managed = parked.session.route.startswith(actions.MANAGED_LEASE_ROUTES)
        if outcome := parking.wake_or_close(loop, project, state, request, current_head, managed=managed):
            return outcome
    if isinstance(seat, str):
        return seat
    session, base = actions.start_worker(
        loop.orcas[seat.host], loop.accounts, project, current_info, seat, action, request, run=loop.run_id,
        machine=loop.machine, round_state=state, before_reserve=partial(execution.check_round, loop, seat.host, project, state),
        tracking_url=None if seat.host == loop.local_host else loop.tracking.url)
    with advisor_lock(repo, issue):
        with open_project(project.database, accounts=loop.machine["accounts"]) as store:
            owned = current_head(store, state) and parking.bind_round(store, state, partial(
                store.open_round_lease, state, session, base=base, managed=session.route.startswith(actions.MANAGED_LEASE_ROUTES)))
            if owned and parked is not None:
                store.forget_parked_coder(parked)
    if not owned:
        stop_reserved_worker(loop.orcas[seat.host], loop.accounts, request, session.dispatch, session.terminal)
        raise OrcaError("the ticket changed before the coder round could be leased")
    reconcile_card(loop.tracking, project, issue, session)
    return f"started cold after {parking.age(parked, loop.clock())} seconds parked" if parked else "started"


def current_head(store, state):
    if state.state == "coding" and state.blocked and state.head_sha is None:
        return True
    head = settlement.fresh_head(state.repository, state.branch)
    if head is None:
        raise TrackingError(f"no fresh head for {state.branch}")
    if head != state.head_sha:
        store.hold_round(state, moved(state, head))
    return head == state.head_sha
