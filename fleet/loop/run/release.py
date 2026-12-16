from functools import partial

from fleet.finish import merged
from fleet.loop.decide import HOLD_STATE, held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.loop.run._receipt import MISMATCH
from fleet.loop.run.advisor import advisor_lock, release_advisor
from fleet.loop.run.board import status_for
from fleet.loop.run.custody import stop_confirmed
from fleet.loop.run.inputs import TrackingError, read_ticket, release_reason_now
from fleet.loop.run.review_custody import stop_reviewer
from fleet.orca.advisor import stop_advisor
from fleet.orca.launch import launched
from fleet.store import open_project, seats
from fleet.store.events import confirm_exit
from fleet.store.releases import release_fence


def requeue_card(tracking, repo, number, row, state=None, *, releasing=False):
    card = row.get("card")
    if card is None:
        return []
    written = []
    status, _ = status_for(read_ticket(row)[0], (card.get("step") or {}).get("text"), state)
    fields = [("stage", None), ("agent", None)]
    if not releasing or status != "Held":
        fields.append(("status", status))
    for field, value in fields:
        current = (card.get(field) or {}).get("text" if field == "agent" else "name")
        if current == value or field == "stage" and current == HOLD_STATE:
            continue
        tracking.write_card(repo, number, field, value)
        written.append(field)
    return written


def requeue_released(tracking, project, issue):
    with open_project(project.database) as store:
        if any(lease.issue == issue for lease in store.list_leases()):
            return []
        state = store.ticket_round(project.repository, issue)
    row = decision_issue(tracking, project.repository, issue)
    return requeue_card(tracking, project.repository, issue, row, state, releasing=True)


def requeue_idle(tracking, project, issue):
    repo = project.repository
    with advisor_lock(repo, issue):
        row = decision_issue(tracking, repo, issue)
        with open_project(project.database) as store:
            if any(lease.issue == issue for lease in store.list_leases()):
                return []
            state, parked = store.ticket_round(repo, issue), store.parked_coder(issue)
        if not idle_card(row, read_ticket(row)[0], state, parked):
            return []
        return requeue_card(tracking, repo, issue, row, state)


def idle_card(row, ticket, state, parked):
    if ticket.card not in ("In Progress", "Active"):
        return False
    if not ticket.open:
        return state.blocked == MISMATCH if state else not merged(row.get("pull_request") or {})
    if state is None and parked is None:
        return True
    return held_or_nonwork(ticket) and (state is None or state.state == "coding")


def release_held(loop, project, lease, accounts):
    reason = partial(release_reason_now, loop.tracking, project.repository, lease.issue, loop.machine["tiers"])
    with advisor_lock(project.repository, lease.issue):
        with release_fence(project.database, lease, reason()) as admitted:
            released = admitted and release(loop.orcas[lease.session.host], project, lease, accounts=accounts,
                                            check_store=loop.accounts)
        if not released:
            return
        record = {"repository": project.repository, "issue": lease.issue, "role": lease.role,
                  "attempt": lease.restarts, "tier": lease.session.tier}
        with loop._results_lock:
            loop._released.append(record | {"kind": "release", "state": "released: held"})
        try:
            written = requeue_released(loop.tracking, project, lease.issue)
        except TrackingError as error:
            loop.log(f"fleet loop: {project.repository}#{lease.issue}: card requeue failed: {error}")
            return
    if written:
        with loop._results_lock:
            loop._released.append(record | {"kind": "card", "state": f"requeued: {', '.join(written)}"})


def idle_card_jobs(loop, project, rows, tickets, states, parked, busy):
    repo, records = project.repository, []
    for row in rows:
        issue = row["number"]
        if (issue in busy or not idle_card(row, tickets[issue], states.get(issue), parked.get(issue))
                or loop.jobs.state((repo, "start", issue, "coder", 0)) == "running"):
            continue
        records.append({"repository": repo, "issue": issue, "role": "coder", "kind": "card", "attempt": 0,
                        "tier": tickets[issue].tier, "state": loop._submit(
                            (repo, "card", issue, "coder", "requeue"), partial(requeue_idle, loop.tracking, project, issue))})
    return records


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
