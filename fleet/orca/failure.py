"""Orca's own account of a failed command: its words and the terminals it left open."""

TERMINAL_GONE = {"terminal_handle_stale", "terminal_not_found"}


class OrcaError(RuntimeError):
    def __init__(self, message, code=None, request=None):
        super().__init__(message)
        self.code = code
        self.request = request  # Orca's ID for joining a request whose outcome is unknown
        self.refused = False  # A new request is safe after a definite refusal.
        self.receipt = {}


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
    """The terminals a failed start's receipt says it opened, so the caller can close them."""
    data = data if isinstance(data, dict) else {}
    found = []
    for item in [*(data.get("effects") or []), *(data.get("residualResources") or [])]:
        if isinstance(item, dict) and item.get("kind") == "terminal" and item.get("action") == "created":
            handle = item.get("id") or item.get("handle")
            if handle and handle not in found:
                found.append(handle)
    return found


def clean_failed_start(orca, error, *, codex):
    receipt = error.receipt
    try:
        if codex and receipt.get("state") == "starting" and (dispatch := receipt.get("dispatchId")):
            orca.stop_worker(dispatch)
            error.refused = True
        elif error.refused:
            for terminal in opened_terminals(receipt):
                orca.close_terminal(terminal)
    except (OrcaError, OSError) as cleanup:
        raise OrcaError(f"{error}; could not close the failed launch shell: {cleanup}") from error
