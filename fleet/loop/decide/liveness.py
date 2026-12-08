from fleet.store import lease_activity


def liveness_action(lease, now, prompt_age, dead_age, generating_cap=None):
    if lease.exited:
        return "restart"
    state = lease_activity(lease.harness, now, generating_cap)
    if state == "dead":
        return "restart"
    if state in ("generating", "tool"):
        return None
    if state == "hung":
        return "interrupt" if lease.harness["turn"].get("interrupted_at") is None else None
    age = now - lease.updated_at
    if state is None and age >= dead_age and not (lease.harness or {}).get("managed"):
        return "restart"
    return "prompt" if lease.prompted_at is None and (state in ("idle", "stale") or age >= prompt_age) else None


def exited_after_handoff(lease, round_state):
    return lease.role == "coder" and lease.exited and round_state is not None and round_state.state != "coding"
