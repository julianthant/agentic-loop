from functools import partial
from time import time

from fleet.loop.run import actions
from fleet.loop.run.actions import AccountHeld, MANAGED_LEASE_ROUTES, SignInRefused, seat_full, start_worker
from fleet.loop.run.custody import gone, recover_replacement, replacement_lock, restart_request_key
from fleet.loop.run.harness import account_key, screen_stop
from fleet.loop.run.inputs import fresh_coder_info
from fleet.loop.run.ownership import fence, retire_orphan, retire_predecessor
from fleet.orca.launch import launched
from fleet.store import Decision, DecisionsStore, events, lease_activity, open_project, record_session_base, seats
from fleet.store.accounts import SIGN_IN_REQUIRED, UNREACHABLE
from fleet.store.submissions import pending_publication, pending_workers, published


def replacement_ids(lease):
    key = f"{lease.repository}#{lease.issue}:replacement:{lease.session.dispatch}"
    return key, f"{key}:pending", f"{key}:launch"


def clear_replacement_decisions(accounts, lease):
    decisions = DecisionsStore(accounts.path)
    for key in replacement_ids(lease):
        decisions.resolve(key)


def replacement_flags(path, project_leases, now):
    decisions = DecisionsStore(path)
    coders = {key: row for leases in project_leases.values() for row in leases if row.role == "coder"
              for key in replacement_ids(row)}
    for decision in decisions.list_decisions():
        if decision.kind != "replacement":
            continue
        if lease := coders.get(decision.message_id):
            yield {"repository": lease.repository, "issue": lease.issue, "tier": lease.session.tier,
                   "condition": "coder-replacement", "reason": decision.body, "at": decision.received_at}
        elif decision.sender in project_leases and decision.received_at < now:
            decisions.resolve(decision.message_id)


def seat_refused(accounts, lease, error):
    if lease.role != "coder":
        return
    decisions = DecisionsStore(accounts.path)
    seat, pending, launch = replacement_ids(lease)
    if not any(row.message_id in (pending, launch) for row in decisions.list_decisions()):
        decisions.add(Decision(seat, "replacement", lease.repository, f"#{lease.issue} no successor seat",
                               f"#{lease.issue} no successor seat: {error}", time()))


def replacement_failed(accounts, project, lease, error):
    if lease.role != "coder":
        return
    old = lease.session
    if not accounts.reservations(seats.verified_exit, old.dispatch, old.host, old.terminal):
        if isinstance(error, AccountHeld) and getattr(error, "fleet_issued", None):
            seat_refused(accounts, lease, error)
        return
    with open_project(project.database) as store:
        if not any(row.issue == lease.issue and row.role == lease.role and row.session == old
                   for row in store.list_leases()):
            return
        pending = store.replacement_request(old.dispatch)
    reason = "successor unconfirmed" if pending else "successor start failed"
    subject = f"#{lease.issue} {reason} after the coder stopped"
    decisions = DecisionsStore(accounts.path)
    seat, uncertain, failed = replacement_ids(lease)
    decisions.resolve(seat)
    decisions.resolve(failed if pending else uncertain)
    decisions.add(Decision(uncertain if pending else failed, "replacement", lease.repository, subject, f"{subject}: {error}", time()))
    if not pending and events.confirm_exit(project.database, old.dispatch, time(), host=old.host, terminal=old.terminal):
        accounts.request_check("loop", follow_up=True)


def queue_publications(loop, project, store, leases):
    pending = pending_workers(store)
    if not pending:
        return
    for lease in leases:
        session = lease.session
        if session.worker_identity not in pending or lease.exited or session.host in loop._down():
            continue
        if orca := loop.orcas.get(session.host):
            report = {"repository": project.repository, "issue": lease.issue, "role": lease.role,
                      "kind": "publish restart", "attempt": lease.restarts, "tier": session.tier}
            loop.jobs.submit(("publish restart", project.repository, session.worker_identity),
                             partial(retry_publication, orca, loop.accounts, project.database, lease),
                             report=report, retry=True, backoff=report, log=loop.log)


def retry_publication(orca, accounts, database, lease):
    with replacement_lock(database, lease.issue, lease.role):
        with open_project(database) as store:
            pending = pending_publication(store, lease.session)
        if pending:
            publish(orca, accounts, database, lease.session, *pending)


def publish(orca, accounts, database, session, values, run):
    actions.publish_environment(orca, accounts, session, values, run=run)
    actions.note_brief(accounts, session.terminal, session.dispatch, sent=True)
    with open_project(database) as store:
        published(store, session)


def restart(orca, old_orca, accounts, project, info, seat, action, lease, *, tracking, run, machine, now=time,
            tracking_url=None, log="restarted", committed=lambda session: None, cleanup_failed=lambda reason: None,
            require_idle=False, orcas=None, automatic=False):
    with replacement_lock(project.database, lease.issue, lease.role):
        if require_idle:
            with open_project(project.database) as store:
                state = store.ticket_round(project.repository, lease.issue)
                current = next((row for row in store.list_leases() if (row.issue, row.role, row.session) ==
                                (lease.issue, lease.role, lease.session)), None)
            if not current or state and state.state != "coding":
                return "skipped: lease changed before admission"
            if ((current.harness or {}).get("turn") != (lease.harness or {}).get("turn")
                    or lease_activity(current.harness, now()) != "idle"):
                return "skipped: worker is live or its exit is unconfirmed"
        info = fresh_coder_info(tracking, project, info)
        try:
            return _restart(orca, old_orca, accounts, project, info, seat, action, lease, run=run, machine=machine,
                            now=now, tracking_url=tracking_url, orcas=orcas, automatic=automatic, log=log,
                            committed=committed, cleanup_failed=cleanup_failed)
        except (RuntimeError, OSError) as error:
            replacement_failed(accounts, project, lease, error)
            raise


def _restart(orca, old_orca, accounts, project, info, seat, action, lease, *, run, machine, now, tracking_url, log,
             orcas, automatic, committed, cleanup_failed):
    old = lease.session
    stopped = screen_stop(old_orca, lease, accounts, now) if old_orca is not None else None
    if stopped == SIGN_IN_REQUIRED:
        if account_key(seat) == account_key(old):
            raise SignInRefused(SIGN_IN_REQUIRED)
    elif stopped == UNREACHABLE:
        if account_key(seat) == account_key(old):
            raise AccountHeld("the chosen account is unreachable; the retry picks another")
    elif stopped and account_key(seat) == account_key(old):
        raise AccountHeld("the chosen account just reached its limit; the retry picks another")
    request = restart_request_key(accounts, project, action, lease)
    if old_orca is not None:
        recover_replacement(old_orca, accounts, project.database, lease, orcas=orcas)
    with open_project(project.database, accounts=machine["accounts"]) as store:
        if automatic and store.replacement_request(old.dispatch) == request:
            return "skipped: replacement still holds question custody"
        answers = [answer for _, answer in store.freeze_brief(lease, request)]
        round_state = store.ticket_round(project.repository, action.issue) if action.role == "coder" else None
        if round_state and (round_state.state != "coding" or round_state.host != seat.host
                            or round_state.branch != info.branch):
            round_state = None

    def transfer(session, base, values, bound_run):
        if old.dispatch != session.dispatch:
            accounts.reservations(seats.predecessor, project.database, lease, request, now())
        with open_project(project.database, accounts=machine["accounts"]) as store:
            transferred = store.restart_session(lease, session, request=request, log=log,
                                                publication=(values, bound_run),
                                                managed=session.route.startswith(MANAGED_LEASE_ROUTES))
        if not transferred:
            retire_orphan(orca, accounts, machine["accounts"], actions.worker_start_key(actions.worker_request(accounts, request)))
            raise RuntimeError("the lease changed before the restart could finish")
        committed(session)
        try:
            publish(orca, accounts, project.database, session, values, bound_run)
        finally:
            with open_project(project.database, accounts=machine["accounts"]) as store:
                record_session_base(store, lease.issue, session.dispatch, base)
            if old_orca is not None and old.dispatch != session.dispatch:
                if not retire_predecessor(old_orca, accounts, machine["accounts"], project.database, lease, request):
                    cleanup_failed("predecessor exit could not be confirmed")
            clear_replacement_decisions(accounts, lease)

    stop_old = partial(fence, old_orca, accounts, machine["accounts"], project.database, lease, request)
    launch = partial(start_worker, orca, accounts, project, info, seat, action, request, run=run, machine=machine,
                     tracking_url=tracking_url, round_state=round_state, frozen_dispatch=old.dispatch,
                     fenced=lambda: old.host == seat.host and not launched(old.dispatch) and stop_old(),
                     publish_restart=transfer)
    try:
        session, _ = launch(answers=answers)
    except AccountHeld as error:
        if account_key(seat) != account_key(old) or not seat_full(error):
            raise
        if old_orca is not None and not launched(old.dispatch) and gone(old_orca, old.dispatch, {"terminal": old.terminal}):
            accounts.reservations(seats.record_exit, old.dispatch, now(), host=old.host, terminal=old.terminal)
        with open_project(project.database, accounts=machine["accounts"]) as store:
            answers = [answer for _, answer in store.freeze_brief(lease, request)]
        session, _ = launch(answers=answers)
    return session
