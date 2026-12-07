import json
from datetime import datetime, timezone
from pathlib import Path

from fleet.store import valid_model_id


def reported_model(payload):
    path = payload.get("transcript_path")
    if isinstance(path, str) and path:
        try:
            transcript = Path(path)
            if transcript.is_file():
                with transcript.open("rb") as stream:
                    for line in _recent_lines(stream):
                        model = _record_model(line)
                        if valid_model_id(model):
                            return model
        except (OSError, ValueError):
            pass
    model = payload.get("model")
    return model if valid_model_id(model) else None


def _recent_lines(stream):
    offset = stream.seek(0, 2)
    partial = []
    while offset:
        length = min(offset, 64 * 1024)
        offset -= length
        stream.seek(offset)
        first, *lines = stream.read(length).split(b"\n")
        if lines:
            partial.append(lines.pop())
            yield b"".join(reversed(partial))
            yield from reversed(lines)
            partial.clear()
        partial.append(first)
    yield b"".join(reversed(partial))


def _record_model(line):
    if b'"model"' not in line:
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    payload = record.get("payload")
    if isinstance(payload, dict):
        if record.get("type") == "turn_context":
            return payload.get("model")
        if record.get("type") == "event_msg" and payload.get("type") == "thread_settings_applied":
            settings = payload.get("thread_settings")
            return settings.get("model") if isinstance(settings, dict) else None
    if record.get("type") == "assistant" and not record.get("isSidechain"):
        message = record.get("message")
        return message.get("model") if isinstance(message, dict) else None
    return None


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
