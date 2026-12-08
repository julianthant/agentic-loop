from time import time

from fleet.orca.custody import host_lock
from fleet.store.accounts import AccountsStore

NO_ORCHESTRATOR = "no orchestrator registered"
_CHECK = "orchestrator"
_WAITING = "orchestrator_waiting"


def registration(accounts):
    return accounts.check_state(_CHECK)["result"] or {}


def register(accounts, terminal):
    with host_lock("orchestrator-mail"):
        accounts.record_check(_CHECK, {"terminal": terminal, "checked_at": time()})


def forget(accounts, expected):
    with host_lock("orchestrator-mail"):
        if registration(accounts) == expected:
            accounts.record_check(_CHECK, {"checked_at": time()})


def log_waiting(store, decision, log):
    accounts = AccountsStore(store.path)
    with host_lock("orchestrator-mail"):
        record = accounts.check_state(_WAITING)["result"] or {}
        logged = set(record.get("messages", ()))
        if decision.message_id not in logged:
            logged.intersection_update(row.message_id for row in store.list_decisions() if row.forward_id is None)
            logged.add(decision.message_id)
            accounts.record_check(_WAITING, {"messages": sorted(logged), "checked_at": time()})
            log(f"fleet loop: mail {decision.message_id}: {NO_ORCHESTRATOR}; waiting for registration")
