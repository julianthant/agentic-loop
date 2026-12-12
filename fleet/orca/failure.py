import time
from uuid import UUID, uuid5

TERMINAL_GONE = {"terminal_handle_stale", "terminal_not_found"}
CODEX_DISCOVERY_TIMEOUT = "account/read failed: workspace routing discovery timed out (code -32603)"


class OrcaError(RuntimeError):
    def __init__(self, message, code=None, request=None):
        super().__init__(message)
        self.code = code
        self.request = request  # Orca's ID for joining a request whose outcome is unknown
        self.refused = False  # A new request is safe after a definite refusal.
        self.receipt = {}
        self.provider_diagnostic = None
        self.observed_at = time.time()


def failure_text(data, stderr):
    data = data if isinstance(data, dict) else {}
    error = data.get("lastError") or data.get("error")
    code = None
    if isinstance(error, dict):
        code = error.get("code")
        if message := error.get("message"):
            return f"{code}: {message}" if code else str(message)
    elif isinstance(error, str) and error.strip():
        return error.strip()
    stage = data.get("failedStage") or data.get("stage")
    words = [str(word) for word in (code, stage and f"stage {stage}", data.get("message")) if word]
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    words += lines[-3:]
    return "; ".join(words) or "Orca gave no error text"


def opened_terminals(data):
    data = data if isinstance(data, dict) else {}
    found = []
    for item in [*(data.get("effects") or []), *(data.get("residualResources") or [])]:
        if isinstance(item, dict) and item.get("kind") == "terminal" and item.get("action") == "created":
            handle = item.get("id") or item.get("handle")
            if handle and handle not in found:
                found.append(handle)
    return found


def clean_failed_start(orca, error, *, codex):
    from fleet.loop.run.ownership import guarded_close

    receipt = error.receipt
    try:
        if codex and receipt.get("state") == "starting" and (dispatch := receipt.get("dispatchId")):
            terminals = opened_terminals(receipt)
            if len(terminals) != 1:
                raise OrcaError("missing or ambiguous terminal in start receipt")
            guarded_close(orca, terminals[0], dispatch=dispatch, action="dispatch")
            error.refused = True
        elif error.refused:
            for terminal in opened_terminals(receipt):
                guarded_close(orca, terminal, dispatch=receipt.get("dispatchId"))
    except (OrcaError, OSError) as cleanup:
        failure = OrcaError(f"{error}; could not close the failed launch shell: {cleanup}", error.code)
        failure.observed_at = error.observed_at
        raise failure from error


def worker_start_receipt(orca, agent, command, *, before_retry=None, hold_replacement=None):
    from fleet.loop.run.ownership import guarded_close

    codex = agent == "codex"
    timeout = orca.timeout
    if codex:
        command += ("--timeout-ms", str(max(1, int(timeout * 1000))))
        timeout += 30
    request_index = command.index("--retry-request") + 1
    evidence = []
    dispatch, terminal = command[request_index], None
    try:
        for attempt in range(2):
            try:
                return guarded_close(orca, terminal, dispatch=dispatch, action="launch",
                                     command=command, timeout=timeout)
            except OrcaError as error:
                if hold_replacement and (error.receipt.get("dispatchId") or opened_terminals(error.receipt)):
                    hold_replacement("supervised replacement launch failed with unresolved resources")
                    error.refused = False
                    raise
                if not (codex and stop_discovery_timeout(orca, error, UUID(command[request_index]), evidence)):
                    clean_failed_start(orca, error, codex=codex)
                    raise
                if attempt:
                    error.refused = True
                    raise
                dispatch, terminal = error.receipt["dispatchId"], discovery_terminal(error.receipt)
                retry = discovery_retry(command[request_index])
                command = (*command[:request_index], retry, *command[request_index + 1:])
                time.sleep(2)
                if before_retry is not None:
                    before_retry(retry)
    except OrcaError as error:
        if evidence:
            error.provider_diagnostic, error.observed_at = evidence[0]
        raise


def discovery_retry(request):
    return str(uuid5(UUID(request), "codex-discovery-retry"))


def worker_settled(orca, dispatch, *, terminal=None):
    if dispatch:
        try:
            info = orca.call("orchestration", "worker-show", "--dispatch", dispatch, "--full")
        except OrcaError as error:
            if error.code in {"dispatch_not_found", "dispatch_inactive"}:
                return True
            raise
        worker, resource = info.get("worker") or {}, info.get("terminalResource") or {}
        if worker.get("state") in {"stopped", "lost"} or resource.get("releaseState") == "released":
            return True
        connected = (info.get("terminal") or {}).get("connected")
        if isinstance(connected, bool):
            return not connected
        terminal = resource.get("terminalHandle") or worker.get("agentTerminalHandle") or terminal
    if not terminal:
        return False
    try:
        result = orca.call("terminal", "show", "--terminal", terminal)
    except OrcaError as error:
        if error.code in TERMINAL_GONE:
            return True
        raise
    return (result.get("terminal") or {}).get("connected") is False


def settled_worker_start(orca, request):
    original = orca.call("orchestration", "request-show", "--request", request, "--full")
    if not dead_start(orca, original):
        return False
    receipt = original["receipt"]
    if receipt.get("state") == "outcome_unknown" and receipt.get("turnStart") == "unobserved":
        retry = orca.call("orchestration", "request-show", "--request", discovery_retry(request), "--full")
        return retry.get("state") == "absent" or dead_start(orca, retry)
    return True


def dead_start(orca, status):
    if (status.get("state"), status.get("method")) != ("completed", "orchestration.workerStart"):
        return False
    receipt = status.get("receipt") or {}
    if dispatch := receipt.get("dispatchId"):
        return worker_settled(orca, dispatch)
    return (receipt.get("state") or receipt.get("status")) == "failed" and not opened_terminals(receipt)


def discovery_terminal(receipt):
    terminals = opened_terminals({"effects": [
        effect for effect in receipt.get("effects") or [] if isinstance(effect, dict) and effect.get("role") == "agent"
    ]})
    return terminals[0] if len(terminals) == 1 else None


def stop_discovery_timeout(orca, error, request, evidence):
    from fleet.loop.run.ownership import guarded_close

    receipt = error.receipt
    if receipt.get("state") != "outcome_unknown" or receipt.get("turnStart") != "unobserved":
        return False
    dispatch = receipt.get("dispatchId")
    terminal = discovery_terminal(receipt)
    if not dispatch or not terminal:
        return False
    stop_key = str(uuid5(request, "codex-discovery-stop"))
    try:
        tail = orca.read_tail(terminal)
    except OrcaError as read_error:
        if read_error.code not in TERMINAL_GONE:
            return False
        status = orca.call("orchestration", "request-show", "--request", stop_key, "--full")
        if status.get("state") != "completed" or status.get("method") != "orchestration.workerStop":
            return False
        stop = status.get("receipt") or {}
    else:
        seen = time.time()
        if CODEX_DISCOVERY_TIMEOUT not in "\n".join(tail):
            return False
        evidence.append((CODEX_DISCOVERY_TIMEOUT, seen))
        stop = guarded_close(orca, terminal, dispatch=dispatch, action="discovery", command=stop_key)
    return (stop.get("dispatchId") == dispatch and stop.get("state") == "stopped"
            and stop.get("processAction") == "closed_agent_terminal")
