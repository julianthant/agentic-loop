from contextlib import contextmanager
from time import time

from fleet.loop.run.custody import saved_intent
from fleet.loop.run.log import NO_SUCCESSOR, UNCONFIRMED_SUCCESSOR, UNRECORDED_STOP
from fleet.store import StoreError, events, open_project, seats
from fleet.store.accounts import AccountsStoreError


@contextmanager
def report_stopped(accounts, database, lease, request):
    try:
        yield
    except Exception as error:
        try:
            note = stopped_outcome(accounts, database, lease, request)
        except (StoreError, AccountsStoreError):
            note = UNRECORDED_STOP
        if note:
            error.add_note(note)
        raise


def stopped_outcome(accounts, database, lease, request):
    old = lease.session
    if not accounts.reservations(seats.verified_exit, old.dispatch, old.host, old.terminal):
        return None
    with open_project(database) as store:
        if not any((row.issue, row.role, row.session.worker_identity) == (lease.issue, lease.role, old.worker_identity)
                   for row in store.list_leases()):
            return None
    intent = saved_intent(accounts, request)
    if intent is not None and (intent.get("operation") or not intent.get("prepare_base")):
        return UNCONFIRMED_SUCCESSOR
    if events.confirm_exit(database, old.dispatch, time(), terminal=old.terminal, host=old.host, text=NO_SUCCESSOR):
        accounts.request_check("loop", follow_up=True)
    return NO_SUCCESSOR
