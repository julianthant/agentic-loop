import json
import re
import subprocess
from os import environ
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from fleet.orca.failure import TERMINAL_GONE, OrcaError

_OPERATION = re.compile(r"^\d{13}-[0-9a-f]{32}$")

LAUNCH_PREFIX = "launch-"
UNKNOWN_LAUNCH = {None, "agent_session_operation_unknown", "agent_session_operation_conflict", "runtime_timeout"}


def launch_dispatch(request):
    return LAUNCH_PREFIX + str(uuid5(NAMESPACE_URL, request))


def launched(dispatch):
    return (dispatch or "").startswith(LAUNCH_PREFIX)


def launch_operation(request, now_ms):
    return f"{now_ms:013d}-{uuid5(NAMESPACE_URL, request).hex}"


def launch_agent(orca, worktree, agent, model, effort, brief, request, operation, host=None, note_host=None):
    try:
        result = orca.call("agent", "launch", "--agent", agent, "--worktree", f"path:{worktree}",
                           "--model", model, *(("--effort", effort) if effort else ()), "--surface", "terminal",
                           "--prompt", brief, "--retry-launch", operation)
    except OrcaError as error:
        error.refused = error.code not in UNKNOWN_LAUNCH and error.request is None
        raise
    outcome = result.get("outcome") or {}
    handle = outcome.get("handle") if outcome.get("kind") == "terminal" else None
    delivered = (result.get("prompt") or {}).get("outcome")
    if handle and delivered != "handed-to-terminal":
        problem = f"agent launch opened {handle} but its /goal prompt was {delivered or 'not reported'}"
        host = outcome.get("executionHostId") or host or listed_host(orca, worktree, handle)
        if host and note_host is not None:
            note_host(host)
        if not stopped(orca, worktree, handle, outcome.get("paneKey"), host):
            raise OrcaError(f"{problem}; Orca has not confirmed it stopped, so a retry replays it")
        failure = OrcaError(f"{problem}; it is stopped")
        failure.refused = True
        raise failure
    return {"dispatchId": launch_dispatch(request), "accountId": result.get("accountId"),
            "paneKey": outcome.get("paneKey"), "executionHostId": outcome.get("executionHostId") or host,
            "effects": [{"kind": "terminal", "role": "agent", "id": handle}] if handle else []}


def listed_host(orca, worktree, handle):
    try:
        listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    except OrcaError:
        return None
    hosts = {row.get("executionHostId") for row in listing.get("terminals") or [] if row.get("handle") == handle}
    return hosts.pop() if len(hosts) == 1 else None


def stopped(orca, worktree, handle, pane, host):
    try:
        orca.call("terminal", "close", "--terminal", handle)
        return True
    except OrcaError as error:
        if error.code not in TERMINAL_GONE:
            return False
    if not pane:
        return False
    listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    rows = [row for row in listing.get("terminals") or []
            if row.get("recordedPaneKey") == pane or row.get("handle") == handle]
    if rows:
        return all(row.get("handle") != handle and stopped(orca, worktree, row["handle"], None, None) for row in rows)
    return covered(listing, host)


def absent(orca, worktree, handle, pane, host):
    if not pane:
        return False
    listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    return covered(listing, host) and not any(
        row.get("recordedPaneKey") == pane or row.get("handle") == handle for row in listing.get("terminals") or [])


def covered(listing, host):
    return bool(host) and not listing.get("truncated") and host in ((listing.get("hostScope") or {}).get("hostIds") or ())


def receipt_from_operation(row):
    outcome = row.get("outcome") if isinstance(row, dict) else None
    launch = outcome.get("launch") if isinstance(outcome, dict) else None
    if not isinstance(launch, dict) or outcome.get("status") != "succeeded":
        return {"state": "absent"}
    terminal = launch.get("outcome") if isinstance(launch.get("outcome"), dict) else {}
    return {"accountId": launch.get("accountId"), "outcome": terminal,
            "prompt": launch.get("prompt") if isinstance(launch.get("prompt"), dict) else {}}


def operation_database():
    root = environ.get("ORCA_USER_DATA_PATH")
    if not root:
        home = Path.home()
        for candidate in (home / "Library" / "Application Support" / "orca", home / ".local" / "share" / "orca"):
            if candidate.is_dir():
                root = str(candidate)
                break
    if not root:
        return None
    return Path(root) / "agent-session-domain.db"


def read_stored_launch(operation):
    if not _OPERATION.fullmatch(operation or ""):
        return {"state": "absent"}
    path = operation_database()
    if path is None or not path.is_file():
        return {"state": "absent"}
    script = ("PRAGMA query_only=ON; SELECT row_json FROM agent_session_operations "
              f"WHERE operation_id = '{operation}';")
    try:
        result = subprocess.run(["sqlite3", str(path), script], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {"state": "absent"}
    if result.returncode != 0 or not result.stdout.strip():
        return {"state": "absent"}
    try:
        return receipt_from_operation(json.loads(result.stdout))
    except ValueError:
        return {"state": "absent"}
