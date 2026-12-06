"""Names for sessions started with agent launch, which Orca runs outside any Run and gives no Dispatch."""

from uuid import NAMESPACE_URL, uuid5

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
