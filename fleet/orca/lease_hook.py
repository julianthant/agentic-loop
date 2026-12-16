import json
import os
import shlex
import signal
import subprocess
from pathlib import PurePath

from fleet.store.activity import MAX_COMPLETIONS, tool_digest

from .harness import reported_model, transcript_lines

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
    if "agent_id" in payload:
        return {"kind": "nested-tool"} if event and event["kind"] in ("tool-start", "tool-end") else None
    if event is None or not isinstance(session, str) or not session:
        return event
    event["session_id"] = session
    if "transcript_path" in payload or "model" in payload:
        lines = transcript_lines(payload.get("transcript_path"))
        event["model"] = reported_model(payload, lines)
        if "transcript_path" in payload:
            event["context_tokens"] = next((n for line in reversed(lines)
                                            if (n := context_record(line)) is not None), None)
            if event["kind"] in ("tool-start", "tool-end"):
                completed = completed_tools(lines, session)
                if completed:
                    event["completed"] = completed
    return event


def completed_tools(lines, session):
    completed = set()
    for line in reversed(lines[:-1]):
        if b'"tool_result"' not in line:
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (not isinstance(row, dict) or row.get("type") != "user" or row.get("sessionId") != session
                or row.get("isSidechain") is not False or "agentId" in row or "agent_id" in row):
            continue
        message = row.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (not isinstance(block, dict) or block.get("type") != "tool_result"
                    or not isinstance(block.get("content"), (str, list))
                    or not isinstance(block.get("is_error", False), bool)):
                continue
            ident = block.get("tool_use_id")
            if isinstance(ident, str) and 0 < len(ident) <= 256 and ident.isascii() and ident.isprintable():
                completed.add(tool_digest(session, ident))
                if len(completed) == MAX_COMPLETIONS:
                    return sorted(completed)
    return sorted(completed)


def context_record(line):
    if b'"token_count"' not in line and b'"usage"' not in line:
        return None
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    if record.get("type") == "event_msg":
        payload = record.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            return None
        info = payload.get("info")
        usage = info.get("last_token_usage") if isinstance(info, dict) else None
        keys = ("input_tokens",)
    elif record.get("type") == "assistant" and not record.get("isSidechain"):
        message = record.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    else:
        return None
    if isinstance(usage, dict) and "input_tokens" in usage:
        values = [usage.get(key, 0) for key in keys]
        if all(type(value) is int and 0 <= value < 2**31 for value in values) and sum(values) < 2**31:
            return sum(values)
    return None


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
