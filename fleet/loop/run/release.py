from fleet.loop.run.advisor import release_advisor
from fleet.loop.run.custody import stop_confirmed
from fleet.loop.run.inputs import release_reason_now
from fleet.loop.run.review_custody import stop_reviewer
from fleet.orca.advisor import stop_advisor
from fleet.orca.launch import launched
from fleet.store import open_project, seats
from fleet.store.events import confirm_exit


def stop_blocked_worker(loop, project, lease):
    if release_reason_now(loop.tracking, project.repository, lease.issue, loop.machine["tiers"]):
        return "skipped: ticket is held or closed"
    with open_project(project.database) as store:
        current = next((row for row in store.list_leases()
                        if (row.issue, row.role, row.session) == (lease.issue, lease.role, lease.session)), None)
        state = store.ticket_round(project.repository, lease.issue)
    if current is None or state and state.state != "coding":
        return "skipped: coding lease changed"
    if (current.harness or {}).get("turn") is not None:
        return "skipped: worker started its first turn"
    if not current.exited:
        session = current.session
        if not stop_confirmed(loop.orcas[session.host], loop.accounts, session.dispatch, session.terminal,
                              owner=(project.database, lease.issue, lease.role)):
            return "failed: startup-prompt worker exit could not be confirmed"
        confirm_exit(project.database, session.dispatch, loop.clock(), terminal=session.terminal, host=session.host)
    return None


def release(orca, project, lease, *, accounts=None, check_store=None, log="released"):
    if lease.role == "reviewer":
        session = lease.session
        if not launched(session.dispatch) and not check_store.reservations(
                seats.stop_evidence, session.dispatch, session.host, session.terminal):
            return stop_lease(orca, project.database, lease, log=log, accounts=check_store)
        if not stop_reviewer(orca, check_store, session.dispatch, session.terminal, host=session.host,
                             owner=(project.database, lease.issue, lease.role),
                             local_host=(accounts or {}).get("local_host", "local")):
            return False
        known = check_store.reservations(seats.stop_evidence, session.dispatch, session.host, session.terminal)
        with open_project(project.database, accounts=accounts) as store:
            return store.release_reviewer(lease, known.get("worktree"), log)
    number = lease.issue
    with open_project(project.database, accounts=accounts) as store:
        current = {row.role: row for row in store.list_leases() if row.issue == number}
    if lease.role not in current or current[lease.role].session != lease.session:
        return False
    if lease.role == "advisor":
        return release_advisor(orca, project.database, number, current["advisor"], accounts=check_store,
                               mark=lambda row: mark_releasing(project.database, row),
                               delete=lambda row: delete_lease(project.database, row, log=log))
    if "advisor" in current:
        return False
    release_advisor(orca, project.database, number, None, mark=None, delete=None, accounts=check_store)
    released = stop_lease(orca, project.database, lease, log=log, accounts=check_store)
    if released and check_store is not None:
        check_store.request_check("loop", follow_up=True)
    return released


def mark_releasing(db, lease):
    with open_project(db) as store:
        with store.owned_lease(lease.issue, lease.role, dispatch=lease.session.dispatch,
                               terminal=lease.session.terminal) as commit:
            store.set_stage(lease.issue, lease.role, "Releasing", commit)


def stop_lease(orca, db, lease, *, log, accounts=None):
    session = lease.session
    stop_advisor(orca, session.dispatch, session.terminal, owner=(db, lease.issue, lease.role), accounts=accounts)
    return delete_lease(db, lease, log=log)


def delete_lease(db, lease, *, log):
    with open_project(db) as store:
        return store.delete_lease(lease.issue, lease.role, session=lease.session, log=log)
