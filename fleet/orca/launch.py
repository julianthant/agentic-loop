import logging
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from uuid import NAMESPACE_URL, uuid5

from fleet.orca.failure import TERMINAL_GONE, OrcaError
from fleet.store.launch_receipts import launch_receipt

LAUNCH_PREFIX = "launch-"
LOCAL_EXECUTION_HOST = "local"
UNKNOWN_LAUNCH = {None, "pane_unconfirmed", "agent_session_operation_unknown", "agent_session_operation_conflict", "runtime_timeout"}


def launch_dispatch(request):
    return LAUNCH_PREFIX + str(uuid5(NAMESPACE_URL, request))


def launched(dispatch):
    return (dispatch or "").startswith(LAUNCH_PREFIX)


def launch_operation(request, now_ms):
    return f"{now_ms:013d}-{uuid5(NAMESPACE_URL, request).hex}"


def accepted_launch(request, operation):
    support = (Path.home() / "Library/Application Support" if sys.platform == "darwin"
               else Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")))
    root = Path(os.environ.get("ORCA_USER_DATA_PATH") or support / "orca")
    row = launch_receipt(root / "agent-session-domain.db", operation)
    match row:
        case {"status": "succeeded", "launch": {"worktreeId": str(workspace),
              "prompt": {"outcome": "handed-to-terminal"},
              "outcome": {"kind": "terminal", "handle": str(terminal), "paneKey": str(pane)} as outcome}}:
            worktree = workspace.partition("::")[2]
            if terminal.strip() and pane.strip() and Path(worktree).is_absolute():
                return {"dispatch": launch_dispatch(request), "terminal": terminal, "pane": pane,
                        "execution_host": outcome.get("executionHostId"), "worktree": worktree}
    return None


def launch_agent(orca, worktree, agent, model, effort, brief, request, operation, host=None, note_host=None,
                 hold_replacement=None):
    from fleet.loop.run.ownership import guarded_close
    try:
        result = guarded_close(orca, dispatch=launch_dispatch(request), action="agent", operation=operation,
                               command=("--agent", agent, "--worktree", f"path:{worktree}", "--model", model,
                                        *(("--effort", effort) if effort else ()), "--surface", "terminal", "--prompt", brief))
    except OrcaError as error:
        error.refused = error.code not in UNKNOWN_LAUNCH | TERMINAL_GONE and error.request is None
        raise
    outcome = result.get("outcome") or {}
    handle = outcome.get("handle") if outcome.get("kind") == "terminal" else None
    delivered = (result.get("prompt") or {}).get("outcome")
    if handle and delivered != "handed-to-terminal":
        problem = f"agent launch opened {handle} but its prompt was {delivered or 'not reported'}"
        if hold_replacement is not None:
            hold_replacement("replacement prompt delivery unconfirmed")
            raise OrcaError(f"{problem}; replacement held for release", "pane_unconfirmed")
        host = outcome.get("executionHostId") or host or listed_host(orca, worktree, handle)
        if host and note_host is not None:
            note_host(host)
        try:
            confirmed = stopped(orca, worktree, handle, outcome.get("paneKey"), host, dispatch=launch_dispatch(request))
        except OrcaError as error:
            raise OrcaError(f"{problem}; cannot verify stop: {error}", "pane_unconfirmed") from error
        if not confirmed:
            raise OrcaError(f"{problem}; Orca has not confirmed it stopped, so a retry replays it", "pane_unconfirmed")
        failure = OrcaError(f"{problem}; it is stopped")
        failure.refused = True
        raise failure
    host = outcome.get("executionHostId") or host
    if handle and not host:
        host = listed_host(orca, worktree, handle)
    return {"dispatchId": launch_dispatch(request), "accountId": result.get("accountId"),
            "paneKey": outcome.get("paneKey"), "executionHostId": host,
            "effects": [{"kind": "terminal", "role": "agent", "id": handle}] if handle else []}


class WorkerTerminalGone(OrcaError):
    pass


@contextmanager
def worker_terminal(orca, worktree, started):
    try:
        yield started["terminal"]
    except OrcaError as error:
        if error.refused or error.code == "pane_unconfirmed":
            raise
        if error.code not in TERMINAL_GONE:
            raise OrcaError(str(error), "pane_unconfirmed") from error
        if launched(started["dispatch"]):
            try:
                gone = absent(orca, worktree, started["terminal"], started.get("pane"), started.get("execution_host"),
                              dispatch=started["dispatch"])
            except OrcaError as listing_error:
                raise OrcaError(f"cannot check worker pane: {listing_error}", "pane_unconfirmed") from listing_error
            if not gone:
                raise OrcaError("worker handle is gone but its pane may still be live", "pane_unconfirmed") from error
        logging.getLogger(__name__).warning("Worker start failed because its terminal is gone (%s)", error.code)
        raise WorkerTerminalGone(str(error), error.code) from error


class Replay(NamedTuple):
    status: str
    worker: dict | None = None
    error: OrcaError | None = None

    @property
    def terminal_unconfirmed(self):
        return (self.status == "uncertain" and self.error is not None and not self.error.refused
                and self.error.code in TERMINAL_GONE | {"pane_unconfirmed"})


def replay_worker(orca, retire, *, worktree, receipt=None, unissued=False, verification=None, accounts=None, **launch):
    from fleet.loop.run.ownership import guarded_close
    if unissued:
        return Replay("gone" if retire() else "uncertain")
    try:
        worker = guarded_close(orca, action="start", accounts=accounts, start=orca.start_worker,
                               launch=dict(worktree=worktree, **launch)) if launch else receipt
        if not worker:
            return Replay("uncertain", error=OrcaError("worker start has no confirmed receipt", "pane_unconfirmed"))
        verify, path = verification() if verification else (True, worktree)
        if verify:
            with worker_terminal(orca, path, worker) as terminal:
                result = orca.show_terminal(terminal, timeout=5)
                shown = result.get("terminal") if isinstance(result, dict) else None
                connected = shown.get("connected") if isinstance(shown, dict) else None
                if connected is False:
                    raise OrcaError("worker terminal disconnected", "terminal_not_found")
                if connected is not True:
                    raise OrcaError("worker terminal connection is unconfirmed", "pane_unconfirmed")
        return Replay("live", worker)
    except WorkerTerminalGone as error:
        error.refused = retire()
        return Replay("gone" if error.refused else "uncertain", error=error)
    except OrcaError as error:
        return Replay("uncertain", error=error)


def local_execution_host(host, local_host):
    return LOCAL_EXECUTION_HOST if host == local_host else None


def listed_host(orca, worktree, handle):
    try:
        listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    except OrcaError:
        return None
    hosts = {row.get("executionHostId") for row in listing.get("terminals") or [] if row.get("handle") == handle}
    return hosts.pop() if len(hosts) == 1 else None


def stopped(orca, worktree, handle, pane, host, *, accounts=None, dispatch=None, owner=None):
    from fleet.loop.run.ownership import guarded_close
    try:
        guarded_close(orca, handle, action="exact", accounts=accounts, dispatch=dispatch, owner=owner)
        return True
    except OrcaError as error:
        if error.code not in TERMINAL_GONE:
            return False
    if not pane:
        return False
    listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    return bool(host) and listing_absent(listing, handle, pane, host, None)


def absent(orca, worktree, handle, pane, host, *, dispatch=None):
    legacy = not pane or not host
    if legacy and not dispatch:
        return False
    listing = orca.call("terminal", "list", "--worktree", f"path:{worktree}", "--limit", "1000")
    return listing_absent(listing, handle, pane, host, dispatch if legacy else None, require_identity=legacy)


def row_pane(row):
    tab, leaf = row.get("tabId"), row.get("leafId")
    if all(isinstance(part, str) and part.strip() and ":" not in part for part in (tab, leaf)):
        return f"{tab}:{leaf}"
    return None


def row_identified(row, pane, *, require_dispatch=False):
    handle, key = row.get("handle"), row.get("recordedPaneKey")
    if not isinstance(handle, str) or not handle.strip():
        return False
    if key is not None and (not isinstance(key, str) or not key.strip()):
        return False
    if row.get("tabId") is not None or row.get("leafId") is not None:
        return row_pane(row) is not None
    return key is not None or require_dispatch or not pane or ":" not in pane


def names_pane(row, handle, pane):
    if row.get("handle") == handle:
        return True
    tab, leaf = row.get("tabId"), row.get("leafId")
    shown = f"{tab}:{leaf}" if isinstance(tab, str) and isinstance(leaf, str) else None
    return bool(pane) and pane in (row.get("recordedPaneKey"), shown)


def scope_covers(listing, host):
    scope = listing.get("hostScope")
    hosts = scope.get("hostIds") if isinstance(scope, dict) else None
    omitted = scope.get("omittedHostIds", []) if isinstance(scope, dict) else None
    return isinstance(hosts, list) and host in hosts and isinstance(omitted, list) and host not in omitted


def pane_verified(listing, handle, pane, host):
    if not (isinstance(listing, dict) and handle and pane and host):
        return False
    rows = listing.get("terminals")
    if not isinstance(rows, list) or listing.get("truncated"):
        return False
    if not all(isinstance(row, dict) and row_identified(row, pane) for row in rows):
        return False
    matches = [row for row in rows if names_pane(row, handle, pane)]
    if len(matches) != 1 or (matches[0].get("handle"), matches[0].get("executionHostId")) != (handle, host):
        return False
    row = matches[0]
    shown = row_pane(row)
    if shown is not None and shown != pane:
        return False
    if row.get("recordedPaneKey") is not None:
        return row["recordedPaneKey"] == pane and ("hostScope" not in listing or scope_covers(listing, host))
    return shown is not None and scope_covers(listing, host)


def listing_absent(listing, handle, pane, host, dispatch, *, require_identity=False, pane_identity=False):
    if not isinstance(listing, dict):
        return False
    rows = listing.get("terminals")
    scope = listing.get("hostScope")
    hosts = scope.get("hostIds") if isinstance(scope, dict) else None
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h for h in hosts):
        return False
    if not isinstance(rows, list) or listing.get("truncated"):
        return False
    omitted = scope.get("omittedHostIds", [])
    if not isinstance(omitted, list) or (host and (host not in hosts or host in omitted)):
        return False
    if not host and (omitted or scope.get("omittedHostSelectors")):
        return False
    for row in rows:
        if not isinstance(row, dict) or not row_identified(row, pane, require_dispatch=require_identity):
            return False
        if names_pane(row, handle, pane):
            return False
        identity = row.get("dispatchId")
        if dispatch and identity == dispatch:
            return False
        if pane_identity and pane and identity is None and row_pane(row):
            continue
        if require_identity:
            if (not isinstance(identity, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", identity)):
                return False
    return True
