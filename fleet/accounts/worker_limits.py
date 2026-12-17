import json
from collections import defaultdict
from hashlib import sha256

from fleet.accounts.pick import LEASE_DEAD_AGE, model_family
from fleet.store import lease_occupied

HANDOFF = "operator selected this worker for handoff"


def worker_id(lease):
    session = lease.session
    identity = (lease.repository, lease.issue, lease.role, session.account, session.route, session.worker_identity)
    return sha256(json.dumps(identity).encode()).hexdigest()


def workers(leases, accounts, now):
    rows = []
    coders = {(lease.repository, lease.issue) for lease in leases if lease.role == "coder" and not lease.exited}
    for lease in leases:
        session = lease.session
        if (session.account not in accounts or lease.exited
                or not lease_occupied(lease.harness, lease.updated_at, now, LEASE_DEAD_AGE)):
            continue
        sessions = accounts[session.account]["sessions"]
        family = model_family(session.route)
        key = next((k for k in sessions if k.casefold() == family), family) if isinstance(sessions, dict) else None
        movable = lease.role == "coder" or lease.role == "reviewer" and (lease.repository, lease.issue) in coders
        rows.append({"id": worker_id(lease), "movable": movable, "repository": lease.repository, "issue": lease.issue, "role": lease.role,
                     "account": session.account, "family": key, "route": session.route})
    return sorted(rows, key=lambda row: (row["repository"], row["issue"], row["role"]))


def selections(accounts, rows, requested):
    groups = defaultdict(list)
    for row in rows:
        groups[row["account"], row["family"]].append(row)
    selected, missing = set(), 0
    for (name, family), group in groups.items():
        account = accounts[name]
        cap = account["sessions"]
        if isinstance(cap, dict):
            cap = cap.get(family, 0)
        movable = {row["id"] for row in group if row["movable"]}
        required = min(len(movable), max(0, len(group) - (cap if account["enabled"] else 0)))
        chosen = movable & requested
        if len(chosen) == required:
            selected.update(chosen)
        else:
            missing += required
    return selected, missing


def handoffs(machine, leases, now):
    if "worker_handoffs" not in machine:
        return [], 0
    accounts = machine["worker_accounts"]
    rows = workers(leases, accounts, now)
    selected, missing = selections(accounts, rows, machine["worker_handoffs"])
    return [(lease, HANDOFF) for lease in leases if worker_id(lease) in selected], missing
