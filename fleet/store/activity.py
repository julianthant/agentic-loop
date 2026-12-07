from os import environ

HARNESS_FRESH = 3 * 60


def lease_activity(harness, now, generating_cap=None):
    harness = harness or {}
    observation = harness.get("observed_at")
    observed = observation is not None and 0 <= now - observation <= HARNESS_FRESH
    if observed and (harness.get("liveness") in ("exited", "dead") or
                     harness.get("terminal_state") in ("exited", "released")):
        return "dead"
    turn = harness.get("turn")
    if turn is None:
        return "live" if observed and harness.get("liveness") == "live" else None
    if turn["phase"] == "idle":
        return "idle"
    if turn["tools"]:
        return "tool" if all(now < deadline for deadline in turn["tools"].values()) else "hung"
    if generating_cap is None:
        generating_cap = max(1, int(environ.get("FLEET_GENERATING_CAP_SECONDS", "900")))
    start = turn["at"]
    if observed and start <= (output := harness.get("output_at") or 0) <= now:
        start = output
    return "generating" if now - start < generating_cap else "stale"


def lease_occupied(harness, updated_at, now, legacy_lifetime):
    state = lease_activity(harness, now)
    return state != "dead" and (state in ("generating", "tool") or now - updated_at < legacy_lifetime)
