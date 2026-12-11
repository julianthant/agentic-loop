import json

from fleet.loop.run import rounds
from fleet.loop.run.gates import gate_pending, gate_round_notes, is_gate_round, queued_gate


def ready(loop, state, gate, row):
    if not gate_pending(gate, row.get("comments") or [], state.head_sha):
        return False
    queued_run = queued_gate(state).get("run")
    if queued_run is None:
        return True
    repo = state.repository
    workflow = loop.tracking.task_workflow(repo)
    latest = rounds.latest_run(loop.tracking.commit_runs(repo, state.head_sha).values(), state, workflow)
    return latest is not None and [latest["id"], latest.get("run_attempt")] == queued_run


def renamed(state, gate):
    return is_gate_round(state) and queued_gate(state).get("gate", gate) != gate


def rebuild(store, state, gate):
    if not renamed(state, gate):
        return state
    record = queued_gate(state) | {"gate": gate}
    return store.refresh_gate_round(state, gate_round_notes(state, gate), json.dumps(record))


def attempts(state):
    count = queued_gate(state).get("attempts", 0)
    return count if type(count) is int and count >= 0 else 0


def retry_action(state):
    if is_gate_round(state):
        count = attempts(state)
        if count >= rounds.ROUND_LIMIT:
            return f"stuck: {count} gate rounds", "landing-gate", False
        return None, None, False
    if state.ci_rounds >= rounds.ROUND_LIMIT:
        landing_retry = state.state == "landing_retry"
        label = "CI or landing" if landing_retry else "red CI"
        condition = "landing-round" if landing_retry else "ci-round"
        return f"stuck: {state.ci_rounds} {label} rounds", condition, True
    return None, None, False


def prepare_dispatch(loop, store, state, gate, row):
    if not is_gate_round(state):
        return state
    if ready(loop, state, gate, row):
        return rebuild(store, state, gate)
    store.settle_landing(state, "landing")
    return None
