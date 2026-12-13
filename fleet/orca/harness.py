import json
import re
from datetime import datetime, timezone
from pathlib import Path

from fleet.store import valid_model_id

_USAGE_LIMIT = re.compile(r"usage limit|hit your limit|limit reached|quota exceeded|out of credits", re.IGNORECASE)
_TURN_COMPLETION = re.compile(r"^(?:[─━]*\s*Worked for <?\d|[✻✽✶✳✢·]\s+\w+ for \d)")


def quota_lines(tail):
    limits = []
    latest = None
    for row in tail:
        line = re.sub(r"\x1b\[[0-9;]*m", "", row).strip()
        if _TURN_COMPLETION.match(line):
            latest = None
        elif not line.startswith(("›", "❯", "•", "⏺")) and _USAGE_LIMIT.search(line):
            latest = line
            limits.append(line)
    return limits, latest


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


def matches_worker(info, dispatch, terminal, *, allow_missing=False):
    if not terminal or not isinstance(info, dict) or info.get("dispatchId", dispatch) != dispatch:
        return False
    worker, resource, record, shown = (
        {} if info.get(key) is None else info[key] for key in ("worker", "terminalResource", "dispatch", "terminal")
    )
    if not all(isinstance(part, dict) for part in (worker, resource, record, shown)):
        return False
    if record.get("id", dispatch) != dispatch or any(
            part.get("dispatchId", dispatch) != dispatch for part in (worker, resource, record, shown)):
        return False
    handles = worker.get("agentTerminalHandle"), resource.get("terminalHandle"), shown.get("handle")
    return (allow_missing or terminal in handles) and all(value is None or value == terminal for value in handles)


def observed_exit(info):
    worker, resource, harness = info.get("worker") or {}, info.get("terminalResource") or {}, read_harness(info, 0)
    return (worker.get("state") in {"stopped", "lost"} or resource.get("releaseState") == "released"
            or harness["liveness"] in ("exited", "dead") or harness["terminal_state"] in ("exited", "released")
            or harness["connected"] is False)
