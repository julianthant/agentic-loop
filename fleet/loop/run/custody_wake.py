from functools import partial

from fleet.store import custody, open_project


def wake(loop, project, store):
    leases = {lease.issue: lease for lease in store.list_leases() if lease.role == "coder"}
    exempt = set()
    for row in custody.waiting(store):
        lease = leases.get(row["issue"])
        if lease is None:
            continue
        if row["state"] == "queued":
            exempt.add(lease.session.dispatch)
            continue
        if not lease.exited:
            exempt.add(lease.session.dispatch)
            if not loop.paused and lease.session.host in loop.orcas and lease.session.host not in loop._down():
                loop.jobs.submit((project.repository, "custody", row["seq"], *lease.session.worker_identity),
                                 partial(_mail, loop, project, row, lease.session))
    return exempt


def _mail(loop, project, row, session):
    resource, issue = row["resource"], row["issue"]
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
