import os
import shlex
import signal
import subprocess
from pathlib import PurePath

from .harness import reported_model

DEFAULT_TOOL_TIMEOUT = 120
MAX_TOOL_TIMEOUT = 24 * 3600
EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")


def tool_timeout(tool):
    declared = tool.get("timeout_ms", tool.get("timeout"))
    if type(declared) in (int, float) and 0 < declared <= MAX_TOOL_TIMEOUT * 1000:
        return declared / 1000
    command = tool.get("command")
    if isinstance(command, str):
        try:
            executable, verb, seconds, *_ = shlex.split(command)
            if PurePath(executable).name == "fleet" and verb == "bounded":
                return bounded_duration(seconds)
        except ValueError:
            pass
    return DEFAULT_TOOL_TIMEOUT


def lifecycle_event(payload):
    if not isinstance(payload, dict):
        return None
    event = _event(payload)
    session = payload.get("session_id")
    if (event is not None and "agent_id" not in payload and isinstance(session, str) and session
            and ("transcript_path" in payload or "model" in payload)):
        event["model"] = reported_model(payload)
        event["session_id"] = session
    return event


def _event(payload):
    name = payload.get("hook_event_name")
    if name == "UserPromptSubmit":
        return {"kind": "prompt"}
    if name in ("Stop", "Interrupt", "StopFailure"):
        return {"kind": "stop"}
    tool_id = payload.get("tool_use_id")
    if not isinstance(tool_id, str) or not tool_id:
        return None
    if name == "PreToolUse":
        tool = payload.get("tool_input")
        return {"kind": "tool-start", "id": tool_id, "timeout": tool_timeout(tool if isinstance(tool, dict) else {})}
    if name in ("PostToolUse", "PostToolUseFailure"):
        return {"kind": "tool-end", "id": tool_id}
    return None


def bounded_duration(value):
    seconds = int(value)
    if not 0 < seconds <= MAX_TOOL_TIMEOUT:
        raise ValueError(f"timeout must be between 1 and {MAX_TOOL_TIMEOUT} seconds")
    return seconds


def run_bounded(argv, timeout):
    process = subprocess.Popen(argv, start_new_session=True)
    try:
        return process.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)
        return 124 if isinstance(error, subprocess.TimeoutExpired) else 130
