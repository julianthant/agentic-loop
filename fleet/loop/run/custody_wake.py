from functools import partial

from fleet.config.project import ConfigError, load_project
from fleet.loop.decide import held_or_nonwork
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.inputs import read_ticket
from fleet.store import StoreError, custody, lease_activity, open_project


MAX_MINUTES = 60


def gone(lease, now):
    return lease.exited or lease_activity(lease.harness, now) == "dead"


def exemptions(loop, prepared, now):
    exempt, loop.custody_flags = set(), {}
    for project, rows in prepared:
        tickets = {ticket.issue: ticket for ticket, _ in (read_ticket(row, loop.machine["tiers"]) for row in rows)}
        try:
            with open_project(project.database, accounts=loop.machine["accounts"]) as store:
                exempt |= wake(loop, project, store, tickets, now)
                loop.custody_flags[project.repository] = overdue(loop, project, store, now)
        except StoreError as error:
            loop.log(f"fleet loop: {project.repository}: {error}")
    return exempt


def wake(loop, project, store, tickets, now):
    leases = {lease.issue: lease for lease in store.list_leases() if lease.role == "coder"}
    for lease in leases.values():
        if lease.exited:
            try:
                with replacement_lock(project.database, lease.issue, lease.role, blocking=False):
                    custody.drop_exited(store, lease.issue, lease.session)
            except BlockingIOError:
                continue
    waiting = custody.waiting(store)
    recovering = {row["issue"] for row in waiting if row["state"] == "held"
                  and (lease := leases.get(row["issue"])) is not None and gone(lease, now)}
    exempt = set()
    for row in waiting:
        lease, ticket = leases.get(row["issue"]), tickets.get(row["issue"])
        if lease is None or row["issue"] in recovering or ticket is None or not ticket.open or held_or_nonwork(ticket):
            continue
        exempt.add(lease.session.dispatch)
        if (row["state"] == "held" and not loop.paused
                and lease.session.host in loop.orcas and lease.session.host not in loop._down()):
            loop.jobs.submit((project.repository, "custody", row["seq"], *lease.session.worker_identity),
                             partial(_mail, loop, project, row, lease.session))
    return exempt


def overdue(loop, project, store, now):
    held = custody.holds(store)
    if not held:
        return []
    try:
        named = load_project(project.root).get("custody", {})
    except (ConfigError, OSError) as error:
        loop.log(f"fleet loop: {project.repository}: custody limits use the default: {error}")
        named = {}
    tiers = {lease.issue: lease.session.tier for lease in store.list_leases() if lease.role == "coder"}
    flags = []
    for row in held:
        resource, issue = row["resource"], row["issue"]
        minutes = named.get(resource, {}).get("max_minutes", MAX_MINUTES)
        if type(minutes) not in (int, float) or not minutes > 0:
            loop.log(f"fleet loop: {project.repository}: custody.{resource}.max_minutes must be a positive number")
            minutes = MAX_MINUTES
        due = row["since"] + minutes * 60
        if now >= due and issue in tiers:
            flags.append({"repository": project.repository, "issue": issue, "tier": tiers[issue],
                          "condition": f"custody:{resource}", "at": due,
                          "reason": f"has held {resource} for more than {minutes:g} minutes"})
    return flags


def _mail(loop, project, row, session):
    resource, issue = row["resource"], row["issue"]
    if loop.paused:
        return
    with open_project(project.database) as store:
        if not custody.grant_pending(store, row["seq"], issue, session):
            return
    loop.orcas[session.host].send_mail(
        to=session.terminal, kind="handoff", subject=f"#{issue} now holds {resource}",
        body=f"You are next for {resource}. Run fleet custody take {resource} and use the resource only when it reports "
             f"granted. Run fleet custody release {resource} when done.",
        request=f"fleet:custody:{project.repository}:{resource}:{row['seq']}:" + ":".join(session.worker_identity))
    with open_project(project.database, clock=loop.clock) as store:
        custody.told(store, row["seq"], issue, session)
