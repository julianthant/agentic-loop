"""Release a held lease while its recorded session and checkout can still be found."""

from fleet.loop.run.advisor import release_advisor
from fleet.orca import OrcaError
from fleet.orca.adapter import TERMINAL_GONE
from fleet.store import open_project


def release(orca, project, lease):
    """Release a lease under the ticket's advisor lock."""
    if lease.role == "reviewer":
        return stop_lease(orca, project.database, lease)
    number = lease.issue
    with open_project(project.database) as store:
        current = {row.role: row for row in store.list_leases() if row.issue == number}
    if lease.role not in current or current[lease.role].session != lease.session:
        return False
    if lease.role == "advisor":
        return release_advisor(orca, project.database, number, current["advisor"],
                               mark=lambda row: mark_releasing(project.database, row),
                               delete=lambda row: delete_lease(project.database, row))
    if "advisor" in current:
        return False  # keep the coder's spawned-terminal ledger until its advisor has stopped
    release_advisor(orca, project.database, number, None, mark=None, delete=None)
    return stop_lease(orca, project.database, lease)


def mark_releasing(db, lease):
    with open_project(db) as store:
        with store.owned_lease(lease.issue, lease.role, dispatch=lease.session.dispatch,
                               terminal=lease.session.terminal) as commit:
            store.set_stage(lease.issue, lease.role, "Releasing", commit)


def stop_lease(orca, db, lease):
    session = lease.session
    try:
        orca.stop_worker(session.dispatch, terminal=session.terminal)
    except OrcaError as error:
        if error.code not in TERMINAL_GONE | {"dispatch_not_found", "dispatch_inactive"}:
            raise
        orca.close_terminal(session.terminal)
    return delete_lease(db, lease)


def delete_lease(db, lease):
    with open_project(db) as store:
        return store.delete_lease(lease.issue, lease.role, session=lease.session)
