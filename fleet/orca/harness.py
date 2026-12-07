from datetime import datetime, timezone


def read_harness(result, now):
    projection = result.get("projection") or {}
    terminal = result.get("terminal") or {}
    observation = result.get("observation") or {}
    return {
        "liveness": (projection.get("liveness") or {}).get("verdict"),
        "activity": (projection.get("stage") or {}).get("activity"),
        "terminal_state": (projection.get("resource") or {}).get("terminalState"),
        "connected": terminal.get("connected"),
        "output_at": _seconds(terminal.get("lastOutputAt")),
        "progress_at": _seconds((result.get("dispatch") or {}).get("progressUpdatedAt")),
        "waiting": bool(terminal.get("agentWait") or observation.get("agentWait")),
        "observed_at": now,
    }


def _seconds(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value / 1000
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).timestamp()
