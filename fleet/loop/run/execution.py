from collections import Counter

from fleet.accounts import worker_limits
from fleet.execution import digest
from fleet.loop.run import tells
from fleet.store import execution, open_project, ticket_groups
from fleet.store.parked import WAKING_STAGE
from fleet.store.ticket_capacity import deferred


def stop_requests(loop, project, leases):
    if loop.paused:
        return []
    counts = Counter(lease.issue for lease in leases)
    records = []
    for lease in leases:
        if lease.role != "coder" or lease.exited or lease.stage == WAKING_STAGE:
            continue
        host = lease.session.host
        if counts[lease.issue] != 1 or loop._held(lease):
            state = "waiting: finish the review or open question before handoff"
        elif host in loop._down() or host not in loop.orcas:
            state = "waiting: host unavailable"
        else:
            tells.request_handoff(loop, project, lease, worker_limits.PROJECT)
            state = "waiting: save a handoff for the stopped project"
        records.append({"repository": project.repository, "issue": lease.issue, "role": lease.role,
                        "kind": "move", "attempt": lease.restarts, "tier": lease.session.tier, "state": state})
    return records


def resume_allowed(store, issue):
    revision, mode, choices = execution.snapshot(store)
    plan = ticket_groups.assignments(store).get(issue)
    if not revision:
        return plan is None
    signature, selected, _ = choices.get(issue, (None, False, 0))
    return mode == "running" and selected and (plan is None or digest(plan) == signature)


def check_round(loop, host, project, state):
    from fleet.loop.run.actions import HostQuiet, admit_coder_start

    admit_coder_start(loop, host)
    with open_project(project.database) as store:
        if execution.stopped(store) or deferred(state) and not resume_allowed(store, state.issue):
            raise HostQuiet("project execution or ticket selection changed")


def check_start(project, info, before_reserve):
    from fleet.loop.run.actions import HostQuiet

    if before_reserve is not None:
        before_reserve()
    with open_project(project.database) as store:
        generation, mode, choices = execution.snapshot(store)
    if not generation and info.plan is None and info.selection_key is None:
        return
    signature, selected, _ = choices.get(info.issue, (None, False, 0))
    expected = digest(info.plan) if info.plan else info.selection_key
    if mode != "running" or not selected or expected != signature:
        raise HostQuiet("project execution or ticket selection changed")
