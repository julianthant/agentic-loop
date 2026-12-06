"""Errors the Orca adapter raises, and the codes that mean a terminal handle is gone."""

TERMINAL_GONE = {"terminal_handle_stale", "terminal_not_found"}


class OrcaError(RuntimeError):
    """An orca command failed, timed out or answered with something other than ok: true."""

    def __init__(self, message, code=None, request=None):
        super().__init__(message)
        self.code = code
        self.request = request  # Orca's id for a request it says is safe to retry: its outcome is unknown
        self.refused = False  # worker-start failed and created no worker; the next attempt needs a new key
