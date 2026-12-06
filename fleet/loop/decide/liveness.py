HARNESS_FRESH = 3 * 60
HUNG_AGE = 5 * 60
STUCK_HANGS = 2
DEAD_LIVENESS = frozenset({"exited", "dead"})
DEAD_TERMINALS = frozenset({"released"})


def harness_state(harness, now):
    harness = harness or {}
    observed = harness.get("observed_at")
    if observed is None or now - observed > HARNESS_FRESH:
        return None
    if harness.get("liveness") in DEAD_LIVENESS or harness.get("terminal_state") in DEAD_TERMINALS:
        return "dead"
    if harness.get("liveness") != "live":
        return None
    if harness.get("waiting"):
        return "waiting"
    if harness.get("activity") != "working":
        return "idle"
    active = _active_at(harness)
    if active is None:
        return None
    return "working" if now - active < HUNG_AGE else "hung"


def fresh_at(harness, now):
    state = harness_state(harness, now)
    if state == "waiting":
        return now
    if state == "working":
        return min(now, _active_at(harness))
    if state in ("idle", "hung") and harness.get("progress_at") is not None:
        return min(now, harness["progress_at"])
    return None


def hang_streak(harness):
    interrupted = harness.get("interrupted_at")
    if interrupted is None or (harness.get("progress_at") or 0) > interrupted:
        return 0
    return harness.get("hangs", 0)


def liveness_action(lease, now, prompt_age, dead_age):
    state = harness_state(lease.harness, now)
    if state == "dead":
        return "restart"
    if state in ("working", "waiting"):
        return None
    if state == "hung":
        harness = lease.harness
        if hang_streak(harness) >= STUCK_HANGS:
            return "restart"
        interrupted = harness.get("interrupted_at")
        return "interrupt" if interrupted is None or now - interrupted >= HUNG_AGE else None
    age = now - lease.updated_at
    if age >= dead_age:
        return "restart"
    return "prompt" if age >= prompt_age and lease.prompted_at is None else None


def _active_at(harness):
    times = [at for at in (harness.get("output_at"), harness.get("progress_at")) if at is not None]
    return max(times) if times else None
