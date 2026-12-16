from hashlib import sha256
from os import environ

HARNESS_FRESH = 3 * 60
MAX_COMPLETIONS = 128


def tool_digest(ident):
    return sha256(ident.encode("utf-8", "surrogatepass")).hexdigest()


def next_turn(previous, event, now):
    kind = event["kind"]
    tools = {}
    if kind in ("tool-start", "tool-end"):
        pending = previous.get("tools", {})
        tools = pending.copy()
        if kind == "tool-start":
            tools.setdefault(event["id"], now + event["timeout"])
        else:
            tools.pop(event["id"], None)
        if event.get("completed"):
            completed = set(event["completed"])
            tools = {key: deadline for key, deadline in tools.items() if tool_digest(key) not in completed}
        if tools == pending:
            return None
    turn = {"phase": "idle" if kind == "stop" else "generating", "at": now, "tools": tools}
    interrupted = previous.get("interrupted_at")
    if interrupted is not None and any(deadline <= interrupted for deadline in tools.values()):
        turn["interrupted_at"] = interrupted
    return turn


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
