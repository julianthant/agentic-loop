from functools import partial
from time import time

from fleet.loop.run.actions import AccountHeld, MANAGED_LEASE_ROUTES, SignInRefused, seat_full, start_worker
from fleet.loop.run.custody import (fence, recover_replacement, replacement_lock, restart_request_key, saved_intent,
                                    stop_confirmed, stop_reserved_worker)
from fleet.loop.run.harness import account_key, screen_stop
from fleet.loop.run.inputs import fresh_coder_info
from fleet.loop.run.questions import cancel_replacement
from fleet.orca import OrcaError
from fleet.store import lease_activity, open_project, record_session_base
from fleet.store.accounts import SIGN_IN_REQUIRED, UNREACHABLE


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
        return _restart(orca, old_orca, accounts, project, info, seat, action, lease, run=run, machine=machine,
                        now=now, tracking_url=tracking_url, orcas=orcas, automatic=automatic, log=log,
                        committed=committed, cleanup_failed=cleanup_failed)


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
    launch = partial(start_worker, orca, accounts, project, info, seat, action, request, run=run, machine=machine,
                     tracking_url=tracking_url, round_state=round_state, replacement_locked=True)
    try:
        try:
            session, base = launch(answers=answers, fenced=lambda: old.host == seat.host and fence(old_orca, accounts, old))
            stopped_first = False
        except AccountHeld as error:
            if account_key(seat) != account_key(old) or not seat_full(error):
                raise
            with open_project(project.database, accounts=machine["accounts"]) as store:
                answers = [answer for _, answer in store.freeze_brief(lease, request)]
            stopped_first = fence(old_orca, accounts, old)
            if not stopped_first:
                cancel_replacement(project.database, request, machine["accounts"])
                raise
            session, base = launch(answers=answers, fenced=lambda: old.host == seat.host)
    except (OrcaError, OSError):
        if automatic and saved_intent(accounts, request) is None:
            cancel_replacement(project.database, request, machine["accounts"])
        raise
    with open_project(project.database, accounts=machine["accounts"]) as store:
        store.bind_launch(request, session.dispatch)
        transferred = store.restart_session(lease, session, managed=session.route.startswith(MANAGED_LEASE_ROUTES),
                                            log=log)
        already_accepted = not transferred and any((row.issue, row.role, row.session) == (lease.issue, lease.role, session)
                                                   for row in store.list_leases())
    if not transferred and not already_accepted:
        stop_reserved_worker(orca, accounts, request, session.dispatch, session.terminal)
        raise RuntimeError("the lease changed before the restart could finish")
    committed(session)
    with open_project(project.database, accounts=machine["accounts"]) as store:
        record_session_base(store, lease.issue, session.dispatch, base)
    if old_orca is not None and old.dispatch != session.dispatch and not stopped_first:
        if not stop_confirmed(old_orca, accounts, old.dispatch, old.terminal):
            cleanup_failed("predecessor exit could not be confirmed")
    return session
