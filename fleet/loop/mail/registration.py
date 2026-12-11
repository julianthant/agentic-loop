from time import time

from fleet.orca import OrcaError
from fleet.orca.custody import host_lock
from fleet.orca.failure import TERMINAL_GONE
from fleet.store.accounts import AccountsStore, AccountsStoreError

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
            return True
    return False


def verify_registration(orca, path, log):
    accounts = AccountsStore(path)
    try:
        record = registration(accounts)
        if terminal := record.get("terminal"):
            try:
                orca.show_terminal(terminal, timeout=5)
            except OrcaError as error:
                if error.code not in TERMINAL_GONE:
                    raise
                if forget(accounts, record):
                    log(f"fleet loop: orchestrator registration cleared ({error.code})")
    except (OrcaError, AccountsStoreError, TimeoutError) as error:
        log(f"fleet loop: orchestrator check failed: {error}")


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
