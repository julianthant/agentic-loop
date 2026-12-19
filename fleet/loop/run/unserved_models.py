from fleet.loop.decide.model_drift import account_of, drifted, serving
from fleet.store import unserved
from fleet.store.accounts import AccountKey


def note(store, leases, usage, now):
    held = {((row.key.host, row.key.agent, row.key.account), model) for row in usage for model in row.unserved_models}
    served = {(account_of(lease.session), model) for lease in leases if (model := serving(lease, now))}
    changed = False
    for account, model in held & served:
        changed |= bool(store.reservations(unserved.clear, AccountKey(*account), model))
    for lease in leases:
        if not (models := drifted(lease, now)):
            continue
        account = account_of(lease.session)
        if (account, models[0]) in held | served:
            continue
        store.reservations(unserved.record, AccountKey(*account), models[0], served=models[1],
                           repository=lease.repository, issue=lease.issue, role=lease.role, at=now)
        held.add((account, models[0]))
        changed = True
    return served, changed
