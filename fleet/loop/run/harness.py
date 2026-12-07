from functools import partial

from fleet.loop.decide import DEAD_AGE, PROMPT_AGE
from fleet.loop.decide.liveness import harness_state, liveness_action
from fleet.orca.adapter import OrcaError
from fleet.orca.harness import read_harness
from fleet.orca.launch import launched
from fleet.store import open_project

HUNG_PROMPT = ("The loop interrupted your last tool call after its declared deadline. Rerun it with a "
               "timeout, or run a long command through fleet watch -- <command> and end your turn.")


def observations(project, leases, orcas, down, accounts, clock):
    for lease in leases:
        host = lease.session.host
        if host in orcas and host not in down and not launched(lease.session.dispatch):
            yield (("harness", project.repository, lease.issue, lease.role, lease.session.dispatch),
                   partial(observe, orcas[host], project, lease, accounts, clock))


def observe(orca, project, lease, accounts, clock):
    harness = read_harness(orca.worker_state(lease.session.dispatch), clock())
    now = harness["observed_at"]
    with open_project(project.database) as store:
        store.record_harness(lease, harness)
    if harness_state(harness, now) == "dead" and harness_state(lease.harness, now) != "dead":
        accounts.request_check("loop")


def restart_unless_live(orca, project, lease, accounts, clock, restart, generating_cap):
    try:
        observe(orca, project, lease, accounts, clock)
    except OrcaError:
        pass
    with open_project(project.database) as store:
        current = next((row for row in store.list_leases() if (row.issue, row.role) == (lease.issue, lease.role)), None)
    if current is None or current.session != lease.session:
        return None
    if liveness_action(current, clock(), PROMPT_AGE, DEAD_AGE, generating_cap) != "restart":
        return None
    return restart()


def interrupt(orca, project, lease, clock):
    with open_project(project.database) as store:
        current = next((row for row in store.list_leases()
                        if (row.issue, row.role, row.session) == (lease.issue, lease.role, lease.session)), None)
    if current is None or (current.harness or {}).get("turn") != lease.harness["turn"]:
        return
    orca.interrupt(lease.session.terminal)
    orca.send_text(lease.session.terminal, HUNG_PROMPT)
    with open_project(project.database, clock=clock) as store:
        store.mark_interrupted(lease)
