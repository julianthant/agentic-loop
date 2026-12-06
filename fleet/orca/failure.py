"""Orca's own account of a failed command: its words and the terminals it left open."""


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
