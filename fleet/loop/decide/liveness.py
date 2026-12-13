from fleet.store import lease_activity


def answered_idle(lease):
    turn = (lease.harness or {}).get("turn") or {}
    return turn.get("phase") == "idle" and lease.wake is not None


def liveness_action(lease, now, prompt_age, dead_age, generating_cap=None):
    if lease.exited:
        return "restart"
    state = lease_activity(lease.harness, now, generating_cap)
    if state == "dead":
        return "restart"
    if state in ("generating", "tool"):
        return None
    if answered_idle(lease):
        if lease.wake["state"] == "pending":
            return "prompt"
        sent = lease.wake["sent_at"]
        return "restart" if sent is not None and now - sent >= prompt_age else None
    if state == "hung":
        interrupted = lease.harness["turn"].get("interrupted_at")
        if interrupted is None:
            return "interrupt"
        return "restart" if _quiet(lease, now, interrupted) >= dead_age else None
    age = now - lease.updated_at
    if state is None and age >= dead_age and not (lease.harness or {}).get("managed"):
        return "restart"
    if lease.prompted_at is not None:
        return "restart" if state in ("idle", "stale") and _quiet(lease, now) >= dead_age else None
    return "prompt" if state in ("idle", "stale") or age >= prompt_age else None


def _quiet(lease, now, *moments):
    return now - max(lease.updated_at, lease.prompted_at or 0, lease.harness["turn"]["at"], *moments)


def exited_after_handoff(lease, round_state):
    return lease.role == "coder" and lease.exited and round_state is not None and round_state.state != "coding"
