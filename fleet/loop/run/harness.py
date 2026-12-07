from functools import partial

from fleet.loop.decide import DEAD_AGE, PROMPT_AGE
from fleet.loop.decide.liveness import liveness_action
from fleet.loop.run.custody import GONE
from fleet.orca.adapter import OrcaError
from fleet.orca.harness import read_harness
from fleet.store import lease_activity, open_project

HUNG_PROMPT = ("The loop interrupted your last tool call after its declared deadline. Rerun it with a "
               "timeout, or run a long command through fleet watch -- <command> and end your turn.")


def observations(project, leases, orcas, down, accounts, clock):
    for lease in leases:
        host = lease.session.host
        if host in orcas and host not in down:
            yield (("harness", project.repository, lease.issue, lease.role, lease.session.dispatch),
                   partial(observe, orcas[host], project, lease, accounts, clock))


def observe(orca, project, lease, accounts, clock):
    try:
        result = orca.worker_state(lease.session.dispatch, terminal=lease.session.terminal)
    except OrcaError as error:
        with open_project(project.database) as store:
            state = store.ticket_round(project.repository, lease.issue)
        if error.code not in GONE or lease.role != "coder" or not state or state.state != "coding":
            raise
        result = {"projection": {"liveness": {"verdict": "exited"}}}
    harness = read_harness(result, clock())
    now = harness["observed_at"]
    dead = lease_activity(harness, now) == "dead"
    with open_project(project.database) as store:
        store.record_harness(lease, harness)
    if dead and lease_activity(lease.harness, now) != "dead":
        accounts.request_check("loop")


def restart_unless_live(orca, project, lease, accounts, clock, restart, account_config, admit):
    try:
        observe(orca, project, lease, accounts, clock)
    except OrcaError:
        pass

    def work(current):
        with open_project(project.database, accounts=account_config) as store:
            answered = (lease.issue, lease.role) in store.answered_leases()
        if not answered and liveness_action(current, clock(), PROMPT_AGE, DEAD_AGE) != "restart":
            return None
        return restart()
    return admit(project, lease, work)


def interrupt(orca, project, lease, clock, account_config):
    with open_project(project.database, accounts=account_config) as store:
        current = next((row for row in store.list_leases()
                        if (row.issue, row.role, row.session) == (lease.issue, lease.role, lease.session)), None)
    if current is None or (current.harness or {}).get("turn") != lease.harness["turn"]:
        return
    orca.interrupt(lease.session.terminal)
    orca.send_text(lease.session.terminal, HUNG_PROMPT)
    with open_project(project.database, clock=clock) as store:
        store.mark_interrupted(lease)


def ping_host(host, orca, down, lock, log):
    try:
        orca.ping()
    except Exception:
        with lock:
            newly = host not in down
            down.add(host)
        if newly:
            log(f"fleet loop: host {host} does not answer; skipping it")
        return
    with lock:
        back = host in down
        down.discard(host)
    if back:
        log(f"fleet loop: host {host} answers again")
