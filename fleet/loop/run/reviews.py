"""Seat and start the reviewer for a green round head, and retire it once its verdict is recorded."""

from functools import partial

from fleet.accounts.pick import pick_seat
from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import trusted
from fleet.loop.run import actions, rounds, settlement
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.briefs import reviewer_brief
from fleet.loop.run.custody import replacement_lock, stop_confirmed, stop_reserved_worker
from fleet.loop.run.inputs import read_ticket
from fleet.loop.run.seating import seatable
from fleet.orca import OrcaError
from fleet.orca.worker_environment import lease_environment
from fleet.store import open_project
from fleet.store.verdicts import VERDICT_STAGE, legacy_verdicts


def author_models(state):
    return (state.coder_route.split("/")[1],) if state.coder_route else ()


def pick(loop, info, state, seats, accounts, now):
    free = [account for account in seatable(accounts, loop.machine) if account.key.host == state.host]
    chosen = pick_seat(state.tier, info.kind, "reviewer", loop.machine["tiers"], free, seats, now=now,
                       limits=loop.machine["limits"], host=state.host, author_models=author_models(state))
    if chosen.route is None:
        return "waiting: " + "; ".join(chosen.wait_reasons)
    return actions.Seat(chosen.account.host, chosen.account.account, chosen.route, state.tier,
                        same_model_fallback=chosen.same_model_fallback)


def clear_ui(loop, project, state):
    with open_project(project.database) as store:
        if store.match_unleased_round(state) and rounds.current_head(store, state):
            store.clear_review(state)


def start(loop, project, info, seat, action, state, dead=None):
    occupant = (project.database, state.issue, "reviewer")
    with replacement_lock(*occupant):
        start_review(loop, project, seat, state, dead, occupant)


def start_review(loop, project, seat, state, dead, occupant):
    repo, issue = state.key
    fresh = loop.tracking.fresh_issue(repo, issue)
    ticket, current_info = read_ticket(fresh, loop.machine["tiers"])
    if not ticket.open or ticket.open_blockers or current_info.branch != state.branch:
        return
    with open_project(project.database) as store:
        if held_or_nonwork(ticket) and not (dead and store.recoverable_hold(issue)
                                            and not held_or_nonwork(ticket, frozenset({issue}))):
            return
        if not (store.match_dead_review(state, dead.session) if dead else store.match_unleased_round(state)):
            return
        if not rounds.current_head(store, state):
            return
    if not dead and (legacy := legacy_verdicts(trusted(fresh.get("comments") or []), state.head_sha)):
        head = settlement.fresh_head(repo, state.branch)
        with open_project(project.database) as store:
            store.settle_green_legacy(state, head, legacy)
        return
    if dead and not stop_confirmed(loop.orcas[dead.session.host], loop.accounts, dead.session.dispatch,
                                   dead.session.terminal):
        raise OrcaError("waiting for the dead reviewer to stop")
    orca = loop.orcas[seat.host]
    remote = seat.host != loop.local_host
    excluded = author_models(state)
    brief = reviewer_brief(repo, issue, state.head_sha)
    environment = lease_environment(repo, issue, "reviewer", project.database,
                                    remote_worktree=state.worktree if remote else None,
                                    tracking_url=loop.tracking.url if remote else None)
    outgoing = dead and dead.session
    request = rounds.request_key(state, outgoing and outgoing.dispatch)
    with open_project(project.database) as store:
        if not store.claim_loop_review(state, request, outgoing):
            return

    def admit():
        with open_project(project.database) as store:
            if not store.admit_loop_review(state, request, outgoing):
                raise OrcaError("the loop no longer owns this reviewer start")

    try:
        session = actions.launch_worker(
            orca, loop.accounts, loop.machine, seat, run=loop.run_id, worktree=state.worktree,
            excluded_models=excluded, brief=brief, title=f"#{issue} reviewer", request=request,
            environment=environment, occupant=occupant, replacement_locked=True, before_reserve=admit,
        )
    except OrcaError as error:
        if error.refused or isinstance(error, actions.AccountHeld):
            release(project, issue, request, settled=True)
        raise
    finally:
        release(project, issue, request)
    with advisor_lock(repo, issue):
        with open_project(project.database, accounts=loop.machine["accounts"]) as store:
            fallback = session.route.split("/")[1] in excluded
            owned = rounds.current_head(store, state) and (
                store.replace_review_lease(state, dead.session, session, request, fallback=fallback) if dead else
                store.open_review_lease(state, session, request, fallback=fallback,
                                        managed=session.route.startswith(actions.MANAGED_LEASE_ROUTES)))
    if not owned:
        if stop_reserved_worker(orca, loop.accounts, request, session.dispatch, session.terminal):
            release(project, issue, request, settled=True)
        raise OrcaError("the ticket or its head changed before the reviewer could be leased")


def release(project, issue, request, *, settled=False):
    with open_project(project.database) as store:
        store.release_attempt(issue, request, settled=settled)


def settle_verdicts(loop, project, leases):
    down = loop._down()
    for lease in leases:
        if lease.role == "reviewer" and lease.stage == VERDICT_STAGE and lease.session.host in loop.orcas \
                and lease.session.host not in down:
            loop.jobs.submit((project.repository, "verdict stop", lease.issue, "reviewer", lease.session.dispatch),
                             partial(finish, loop, project, lease))


def finish(loop, project, lease):
    session, repo = lease.session, project.repository
    with open_project(project.database) as store:
        if store.answer_pending(lease.issue, "reviewer"):
            return
    if not stop_confirmed(loop.orcas[session.host], loop.accounts, session.dispatch, session.terminal):
        return
    with open_project(project.database) as store:
        verdict = store.canonical_verdict(repo, lease.issue, lease.commit)
        state = store.ticket_round(repo, lease.issue)
    if not verdict or not verdict.url and not settlement.publish(loop.tracking, project.database, verdict, loop.clock()):
        return
    head = settlement.fresh_head(repo, state.branch) if state else None
    with open_project(project.database) as store:
        store.finish_verdict(repo, lease.issue, session, head)
