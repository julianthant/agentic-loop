HARNESS_FRESH = 3 * 60
GENERATING_CAP = 15 * 60
DEAD_LIVENESS = frozenset({"exited", "dead"})
DEAD_TERMINALS = frozenset({"exited", "released"})


def harness_state(harness, now, generating_cap=GENERATING_CAP):
    harness = harness or {}
    observation = harness.get("observed_at")
    observed = observation is not None and 0 <= now - observation <= HARNESS_FRESH
    if observed and (harness.get("liveness") in DEAD_LIVENESS or harness.get("terminal_state") in DEAD_TERMINALS):
        return "dead"
    turn = harness.get("turn")
    if turn is None:
        return "live" if observed and harness.get("liveness") == "live" else None
    if turn["phase"] == "idle":
        return "idle"
    if turn["tools"]:
        return "tool" if all(now < deadline for deadline in turn["tools"].values()) else "hung"
    start = turn["at"]
    if observed and start <= (output := harness.get("output_at") or 0) <= now:
        start = output
    return "generating" if now - start < generating_cap else "stale"


def liveness_action(lease, now, prompt_age, dead_age, generating_cap=GENERATING_CAP):
    state = harness_state(lease.harness, now, generating_cap)
    if state == "dead":
        return "restart"
    if state in ("generating", "tool"):
        return None
    if state == "hung":
        return "interrupt" if lease.harness["turn"].get("interrupted_at") is None else None
    age = now - lease.updated_at
    if state is None and age >= dead_age:
        return "restart"
    return "prompt" if lease.prompted_at is None and (state in ("idle", "stale") or age >= prompt_age) else None
