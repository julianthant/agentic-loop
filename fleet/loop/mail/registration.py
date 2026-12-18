from time import time

from fleet.orca.custody import host_lock

_CHECK = "orchestrator"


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
