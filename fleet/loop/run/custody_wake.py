from functools import partial

from fleet.config.project import ConfigError, load_project
from fleet.loop.decide import held_or_nonwork
from fleet.loop.run.custody import replacement_lock
from fleet.loop.run.inputs import read_ticket
from fleet.store import Decision, DecisionsStore, StoreError, custody, custody_expiry, lease_activity, open_project
from fleet.store.accounts import AccountsStoreError


WARN_LEAD_SECONDS = 120


def gone(lease, now):
    return lease.exited or lease_activity(lease.harness, now) == "dead"


def exemptions(loop, prepared, now):
    exempt, loop.custody_flags = set(), {}
    for project, rows in prepared:
        tickets = {ticket.issue: ticket for ticket, _ in (read_ticket(row, loop.machine["tiers"]) for row in rows)}
        try:
            with open_project(project.database, clock=loop.clock, accounts=loop.machine["accounts"]) as store:
                exempt |= wake(loop, project, store, tickets, now)
                ended = custody_expiry.ended(store)
                held, budgets = _budgets(loop, project, store, ended)
                remind(loop, project, store, held, budgets, now)
                loop.custody_flags[project.repository] = overdue(loop, project, store, held, budgets, now, ended)
        except (StoreError, AccountsStoreError) as error:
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
            _submit(loop, project, row, lease.session)
    return exempt


def overdue(loop, project, store, held, budgets, now, ended, *, include_delivered=True):
    tiers = {lease.issue: lease.session.tier for lease in store.list_leases() if lease.role == "coder"}
    tiers[custody.OPERATOR] = "operator"
    claimed = custody_expiry.claimed(store)
    candidates = []
    in_budget = []
    for row in (*held, *ended):
        when = row.get("ended", now)
        resource, issue = row["resource"], row["issue"]
        minutes = budgets[resource]
        due = row["since"] + minutes * 60
        tier = row.get("tier") or tiers.get(issue)
        if when < due:
            if "ended" in row:
                in_budget.append(row["seq"])
            continue
        if tier is None or row["seq"] in claimed:
            continue
        elapsed = custody.figures(row["since"], when, minutes)["elapsed"]
        candidates.append({"seq": row["seq"], "resource": resource, "issue": issue,
                           "since": row["since"], "tier": tier, "at": due,
                           "reason": f"has held {resource} for {elapsed:g} minutes of a {minutes:g} minute budget"})
    custody_expiry.record_scan(store, candidates, in_budget)
    flags = []
    decisions = DecisionsStore(loop.accounts.path)
    for row in custody_expiry.pending(store, include_delivered=include_delivered):
        repo, issue, resource = project.repository, row["issue"], row["resource"]
        owner = "Operator" if issue == custody.OPERATOR else f"#{issue}"
        url = f"https://github.com/{repo}" if issue == custody.OPERATOR else f"https://github.com/{repo}/issues/{issue}"
        decision = Decision(f"{repo}#{issue}:custody:{resource}:{row['since']}:{row['seq']}", "custody", repo,
                            f"{owner} {row['reason']}", url, row["deadline"])
        if decisions.publish_custody(decision, row["held"]):
            flags.append({"repository": repo, "issue": issue, "tier": row["tier"], "condition": f"custody:{resource}",
                          "at": row["deadline"], "reason": row["reason"]})
        if not row["held"] or not row["delivery"]:
            custody_expiry.acknowledge(store, row["seq"], held=row["held"])
    return flags


def remind(loop, project, store, held, budgets, now):
    if loop.paused:
        return
    leases = {(lease.issue, lease.session.dispatch): lease
              for lease in store.list_leases() if lease.role == "coder" and not lease.exited}
    for row in held:
        budget = budgets[row["resource"]]
        due = row["since"] + budget * 60
        if not (due - WARN_LEAD_SECONDS < now < due):
            continue
        lease = leases.get((row["issue"], row["dispatch"]))
        if lease is None or lease.session.host not in loop.orcas or lease.session.host in loop._down():
            continue
        if not custody.warning_open(store, row["seq"]):
            continue
        _submit(loop, project, row, lease.session)


def _budgets(loop, project, store, extra=()):
    held = custody.holds(store)
    if not held and not extra:
        return held, {}
    named = _named(loop, project)
    budgets = {}
    for row in (*held, *extra):
        resource = row["resource"]
        if resource not in budgets:
            budgets[resource] = _minutes(loop, project, named, resource)
    return held, budgets


def _named(loop, project):
    try:
        named = load_project(project.root).get("custody", {})
    except (ConfigError, OSError) as error:
        loop.log(f"fleet loop: {project.repository}: custody limits use the default: {error}")
        named = {}
    return named if isinstance(named, dict) else {}


def _minutes(loop, project, named, resource):
    entry = named.get(resource, {})
    if not isinstance(entry, dict):
        entry = {}
    raw = entry.get("max_minutes", custody.DEFAULT_MINUTES)
    minutes = custody.budget_minutes(entry)
    if "max_minutes" in entry and minutes != raw:
        loop.log(
            f"fleet loop: {project.repository}: custody.{resource}.max_minutes must be a finite number greater than zero")
    return minutes


def _entry(project, resource):
    try:
        named = load_project(project.root).get("custody", {})
    except (ConfigError, OSError):
        return {}
    if not isinstance(named, dict):
        return {}
    entry = named.get(resource, {})
    return entry if isinstance(entry, dict) else {}


def _submit(loop, project, row, session):
    loop.jobs.submit((project.repository, "custody", row["seq"], *session.worker_identity),
                     partial(_notice, loop, project, row, session))


def _notice(loop, project, row, session):
    if loop.paused:
        return
    _mail(loop, project, row, session)
    with open_project(project.database, clock=loop.clock) as store:
        current = next((item for item in custody.holds(store) if item["seq"] == row["seq"]), None)
    if current is None:
        return
    budget = custody.budget_minutes(_entry(project, current["resource"]))
    deadline = current["since"] + budget * 60
    now = loop.clock()
    if deadline - WARN_LEAD_SECONDS < now < deadline:
        _warn(loop, project, current, session)


def _mail(loop, project, row, session):
    resource, issue = row["resource"], row["issue"]
    if loop.paused:
        return
    with open_project(project.database, clock=loop.clock) as store:
        if not custody.grant_pending(store, row["seq"], issue, session):
            return
    entry = _entry(project, resource)
    minutes = custody.budget_minutes(entry)
    started = (f"Run fleet custody started {resource} when measurement begins. "
               if entry.get("quiet_start") is True else "")
    loop.orcas[session.host].send_mail(
        to=session.terminal, kind="handoff", subject=f"#{issue} now holds {resource}",
        body=f"You are next for {resource} for {minutes:g} minutes. Run fleet custody take {resource} and use the "
             f"resource only when it reports granted. {started}Run fleet custody release {resource} when done.",
        request=f"fleet:custody:{project.repository}:{resource}:{row['seq']}:" + ":".join(session.worker_identity))
    with open_project(project.database, clock=loop.clock) as store:
        custody.told(store, row["seq"], issue, session)


def nudge(loop):
    if loop.paused:
        return
    now = loop.clock()
    horizon = loop.next_check_at
    for project in loop.projects:
        try:
            with open_project(project.database, clock=loop.clock, accounts=loop.machine["accounts"]) as store:
                ended = custody_expiry.ended(store)
                held, budgets = _budgets(loop, project, store, ended)
                soon = [row for row in held if row["since"] + budgets[row["resource"]] * 60 <= horizon]
                remind(loop, project, store, soon, budgets, now)
                overdue(loop, project, store, held, budgets, now, ended, include_delivered=False)
        except (StoreError, AccountsStoreError) as error:
            loop.log(f"fleet loop: {project.repository}: {error}")


def _warn(loop, project, row, session):
    if loop.paused:
        return
    resource, issue, seq = row["resource"], row["issue"], row["seq"]
    budget = custody.budget_minutes(_entry(project, resource))
    deadline = row["since"] + budget * 60
    with open_project(project.database, clock=loop.clock) as store:
        if not custody.warning_open(store, seq):
            return
        current = next((lease for lease in store.list_leases()
                        if lease.issue == issue and lease.role == "coder" and not lease.exited
                        and lease.session.dispatch == row["dispatch"]
                        and lease.session.worker_identity == session.worker_identity), None)
        if current is None or current.session.host not in loop.orcas or current.session.host in loop._down():
            return
    now = loop.clock()
    if now >= deadline:
        return
    shown = custody.figures(row["since"], now, budget)
    loop.orcas[session.host].send_mail(
        to=session.terminal, kind="handoff", subject=f"#{issue} {resource} is near its budget",
        body=f"You have held {resource} for {shown['elapsed']:g} minutes of its {shown['budget']:g} minute budget. "
             f"Release it with fleet custody release {resource}, or ask for more time with fleet ask.",
        request=f"fleet:custody-warn:{project.repository}:{seq}")
    with open_project(project.database, clock=loop.clock) as store:
        custody.mark_warned(store, seq)
