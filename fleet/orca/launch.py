"""Names for sessions started with agent launch, which Orca runs outside any Run and gives no Dispatch."""

from uuid import NAMESPACE_URL, uuid5

from fleet.orca.failure import TERMINAL_GONE, OrcaError

LAUNCH_PREFIX = "launch-"
# Outcomes after which a launch may have started an agent: a retry must replay its operation id, never take a new one.
UNKNOWN_LAUNCH = {None, "agent_session_operation_unknown", "agent_session_operation_conflict", "runtime_timeout"}


def launch_dispatch(request):
    """The lease identity of a launched session, made from its start's request key."""
    return LAUNCH_PREFIX + str(uuid5(NAMESPACE_URL, request))


def launched(dispatch):
    return (dispatch or "").startswith(LAUNCH_PREFIX)


def launch_operation(request, now_ms):
    """Orca's agent launch operation id: the first attempt's epoch milliseconds, then 32 hex digits from the key."""
    return f"{now_ms:013d}-{uuid5(NAMESPACE_URL, request).hex}"


def launch_agent(orca, worktree, agent, model, effort, brief, request, operation, host=None, note_host=None):
    """Start agent with agent launch and shape the receipt like worker-start's; operation replays a launch made.

    host is the launch's execution host saved by an earlier attempt; note_host saves one found before a close.
    """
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
        # Orca replays a stored prompt outcome without sending it again, so only a stopped terminal frees a new launch.
        problem = f"agent launch opened {handle} but its /goal prompt was {delivered or 'not reported'}"
        # Absence proves a stop only on the launch's own execution host. Orca's receipt may not name it, so it is
        # read from the live terminal and saved before the close, for a replay that finds the terminal gone.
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
    """The execution host Orca's terminal list gives for handle, or None when it cannot say."""
    try:
        listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    except OrcaError:
        return None
    hosts = {row.get("executionHostId") for row in listing.get("terminals") or [] if row.get("handle") == handle}
    return hosts.pop() if len(hosts) == 1 else None


def stopped(orca, worktree, handle, pane, host):
    """Close the terminal; it is stopped once a close confirms its process, or Orca's list proves it gone.

    A close can report a process it could not confirm stopped, and a handle can go stale while its pane lives on
    under another, so a gone handle alone proves nothing. Absence counts only for a known pane on a host the list
    covers; a pane listed under a new handle must be closed through that one.
    """
    try:
        orca.call("terminal", "close", "--terminal", handle)
        return True
    except OrcaError as error:
        if error.code not in TERMINAL_GONE:
            return False  # live, unverifiable, or no answer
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
