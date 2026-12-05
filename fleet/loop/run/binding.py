"""Keep the Fleet Run across loop tab restarts."""

from time import time

from fleet.orca import OrcaError
from fleet.orca.custody import host_lock

CHECK_KIND = "loop_run"


def require_run(accounts):
    record = accounts.check_state(CHECK_KIND)["result"] or {}
    if not record.get("run"):
        raise OrcaError("no bound Fleet Run; start the loop in an Orca terminal first")
    return record["run"]


def bind(orca, terminal, accounts):
    with host_lock("loop-run"):
        record = accounts.check_state(CHECK_KIND)["result"] or {}
        run = record.get("run")
        if not run:
            run = orca.create_run(terminal, request=f"fleet:loop-run:{accounts.path}")
            accounts.record_check(CHECK_KIND, {"checked_at": time(), "run": run})
        orca.use_run(run, terminal)
        return run
