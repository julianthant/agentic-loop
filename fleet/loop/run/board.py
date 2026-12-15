import re
from functools import partial

from fleet.github.tickets import tier_kind_lines
from fleet.loop.decide import HOLD_LABELS
from fleet.loop.run._dependency_wait import DEPENDENCY_WAIT, PERSON_STEP
from fleet.store import lease_activity
from fleet.store.tickets import PUBLISHING

IN_FLIGHT = frozenset({*PUBLISHING, "push", "landing", "landing_check"})


def host_names(machine, project_hosts):
    return {*project_hosts, *machine.get("hosts", {}), machine["accounts"].get("local_host", "local")}


def worker_live(role, harness, now):
    harness = harness or {}
    return (role in ("coder", "reviewer") and not harness.get("confirmed_exit")
            and lease_activity(harness, now) != "dead")


def wait_label(line, hosts):
    if PERSON_STEP.match(line):
        return "wait:operator"
    if DEPENDENCY_WAIT.match(line):
        return "wait:ticket"
    detail = line.partition(":")[2].strip().casefold()
    if re.match(r"ci\b", detail):
        return "wait:ci"
    if re.match(r"(?:host|machine|mac|wsl)\b", detail) or any(
            re.match(re.escape(host.casefold()) + r"\b", detail) for host in hosts):
        return "wait:host"
    return "wait:evidence"


def status_for(ticket, step, state=None, live=False, hosts=()):
    if not ticket.open:
        return "Done", None
    if not HOLD_LABELS.isdisjoint(ticket.labels):
        return "Held", None
    if ticket.open_blockers:
        return "Blocked", None
    if state and state.state in IN_FLIGHT:
        return "Active", None
    for text in (state and state.blocked, step):
        line = (text or "").replace("`", " ").strip()
        if re.match(r"Waiting on:\s*\S", line, re.I):
            return "Waiting", wait_label(line, hosts)
    if live:
        return "Active", None
    return "Todo", None


def changes(ticket, row, state, live, hosts, tiers, *, migrate=False):
    step = ((row.get("card") or {}).get("step") or {}).get("text")
    status, wait = status_for(ticket, step, state, live, hosts)
    labels = ticket.labels
    wanted = {wait} if wait else set()
    managed = {name for name in labels if name.startswith("wait:")}
    if ticket.open:
        fields, _ = tier_kind_lines(row.get("body"))
        for key, allowed in (("Tier", tiers), ("Kind", ("backend", "ui"))):
            values = fields[key]
            prefix = key.lower() + ":"
            if len(values) == 1 and values[0] in allowed:
                wanted.add(prefix + values[0])
                managed.update(name for name in labels if name.startswith(prefix))
        if migrate and "later" in labels:
            wanted.add("held")
            managed.add("later")
    return status if status != ticket.card else None, wanted - labels, managed - wanted


def apply_changes(tracking, repo, issue, status, add, remove):
    if status:
        tracking.write_card(repo, issue, "status", status)
    if add or remove:
        return tracking.write_labels(repo, issue, add, remove)
    return set(), set()


def reconcile(loop, project, rows, tickets, states, leases, delegated):
    now = loop.clock()
    live = {lease.issue for lease in leases if worker_live(lease.role, lease.harness, now)}
    repo = project.repository
    hosts = host_names(loop.machine, project.hosts)
    for row in rows:
        issue = row["number"]
        if row.get("card") is None:
            continue
        status, add, remove = changes(tickets[issue], row, states.get(issue), issue in live, hosts, loop.machine["tiers"])
        if issue in delegated or (status == "Active" and tickets[issue].card == "In Progress"
                                  and loop.tracking.active_status.get(repo) == "In Progress"):
            status = None
        if status or add or remove:
            work = partial(apply_changes, loop.tracking, repo, issue, status, add, remove)
            loop.jobs.submit((repo, "board", issue), work, retry=True, log=loop.log, backoff={
                "repository": repo, "issue": issue, "kind": "card", "role": "coder", "attempt": 0,
                "tier": tickets[issue].tier})
