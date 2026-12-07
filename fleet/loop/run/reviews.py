"""Seat and start the reviewer for a green round head, and retire it once its verdict is recorded."""

from functools import partial

from fleet.accounts.pick import pick_seat
from fleet.loop.decide import held_or_nonwork
from fleet.loop.run import actions, rounds
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.briefs import reviewer_brief
from fleet.loop.run.custody import stop_confirmed, stop_reserved_worker
from fleet.loop.run.inputs import TrackingError, read_ticket
from fleet.loop.run.seating import seatable
from fleet.orca import OrcaError
from fleet.orca.worker_environment import lease_environment
from fleet.store import open_project
from fleet.store.tickets import VERDICT_STAGE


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


def clear_ui(project, state):
    with open_project(project.database) as store:
        store.clear_review(state)


def start(loop, project, info, seat, action, state, dead=None):
    repo, issue = state.key
    ticket, current_info = read_ticket(loop.tracking.fresh_issue(repo, issue), loop.machine["tiers"])
    if not ticket.open or held_or_nonwork(ticket) or ticket.open_blockers or current_info.branch != state.branch:
        return
    head = loop.tracking.heads(repo).get(state.branch)
    if head is None:
        raise TrackingError(f"no fresh head for {state.branch}")
    with open_project(project.database) as store:
        if not (store.match_dead_review(state, dead.session) if dead else store.match_unleased_round(state)):
            return
        if head != state.head_sha:
            store.block_round(state, f"{state.branch} moved from the handed-off {state.head_sha[:7]} to {head[:7]}. "
                                     "Hand off the new head or requeue the ticket.")
            return
        if not dead and not store.claim_loop_review(state):
            return
    if dead and not stop_confirmed(loop.orcas[dead.session.host], loop.accounts, dead.session.dispatch,
                                   dead.session.terminal):
        raise OrcaError("waiting for the dead reviewer to stop")
    request = rounds.request_key(state, dead and dead.session.dispatch)
    orca = loop.orcas[seat.host]
    remote = seat.host != loop.local_host
    excluded = author_models(state)
    session = actions.launch_worker(
        orca, loop.accounts, loop.machine, seat, run=loop.run_id, worktree=state.worktree,
        excluded_models=excluded, brief=reviewer_brief(repo, issue, state.head_sha, project.database),
        title=f"#{issue} reviewer", request=request,
        environment=lease_environment(repo, issue, "reviewer", project.database,
                                      remote_worktree=state.worktree if remote else None,
                                      tracking_url=loop.tracking.url if remote else None))
    with advisor_lock(repo, issue):
        with open_project(project.database, accounts=loop.machine["accounts"]) as store:
            fallback = session.route.split("/")[1] in excluded
            owned = (store.replace_review_lease(state, dead.session, session, fallback=fallback) if dead else
                     store.open_review_lease(state, session, fallback=fallback,
                                             managed=session.route.startswith(actions.MANAGED_LEASE_ROUTES)))
    if not owned:
        stop_reserved_worker(orca, loop.accounts, request, session.dispatch, session.terminal)
        raise OrcaError("the ticket changed before the reviewer could be leased")


def settle_verdicts(loop, project, leases):
    down = loop._down()
    for lease in leases:
        if lease.role == "reviewer" and lease.stage == VERDICT_STAGE and lease.session.host in loop.orcas \
                and lease.session.host not in down:
            loop.jobs.submit((project.repository, "verdict stop", lease.issue, "reviewer", lease.session.dispatch),
                             partial(finish, loop, project, lease))


def finish(loop, project, lease):
    session = lease.session
    if stop_confirmed(loop.orcas[session.host], loop.accounts, session.dispatch, session.terminal):
        with open_project(project.database) as store:
            store.finish_verdict(lease.issue, session)
