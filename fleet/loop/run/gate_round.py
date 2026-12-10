from pathlib import Path

from fleet.loop.run.gates import gate_pending, is_gate_round
from fleet.loop.run.inputs import read_ticket


def superseded(loop, state):
    if not is_gate_round(state):
        return False
    repo, issue = state.key
    row = loop.tracking.fresh_issue(repo, issue)
    _, info = read_ticket(row, loop.machine["tiers"])
    if gate_pending(info.gate, row.get("comments") or [], state.head_sha) is None:
        return True
    workflow = loop.tracking.task_workflow(repo)
    runs = [run for run in loop.tracking.commit_runs(repo, state.head_sha).values()
            if run.get("head_sha") == state.head_sha and run.get("head_branch") == state.branch
            and Path(run.get("path") or "").name == workflow]
    latest = max(runs, key=lambda run: (run.get("run_number") or 0, run.get("run_attempt") or 0), default=None)
    return not latest or latest.get("conclusion") != "success"


def release(loop, store, state):
    if not superseded(loop, state):
        return False
    store.settle_landing(state, "landing")
    return True
