from fleet.loop.run.advisor import release_advisor
from fleet.orca.advisor import stop_advisor
from fleet.store import open_project


def release(orca, project, lease, *, accounts=None, log="released"):
    if lease.role == "reviewer":
        return stop_lease(orca, project.database, lease, log=log)
    number = lease.issue
    with open_project(project.database, accounts=accounts) as store:
        current = {row.role: row for row in store.list_leases() if row.issue == number}
    if lease.role not in current or current[lease.role].session != lease.session:
        return False
    if lease.role == "advisor":
        return release_advisor(orca, project.database, number, current["advisor"],
                               mark=lambda row: mark_releasing(project.database, row),
                               delete=lambda row: delete_lease(project.database, row, log=log))
    if "advisor" in current:
        return False
    release_advisor(orca, project.database, number, None, mark=None, delete=None)
    return stop_lease(orca, project.database, lease, log=log)


def mark_releasing(db, lease):
    with open_project(db) as store:
        with store.owned_lease(lease.issue, lease.role, dispatch=lease.session.dispatch,
                               terminal=lease.session.terminal) as commit:
            store.set_stage(lease.issue, lease.role, "Releasing", commit)


def stop_lease(orca, db, lease, *, log):
    session = lease.session
    stop_advisor(orca, session.dispatch, session.terminal)
    return delete_lease(db, lease, log=log)


def delete_lease(db, lease, *, log):
    with open_project(db) as store:
        return store.delete_lease(lease.issue, lease.role, session=lease.session, log=log)
