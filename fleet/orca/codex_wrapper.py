import os
import shutil

from fleet.orca.failure import OrcaError

BYPASS_FLAG = "--dangerously-bypass-hook-trust"
READ_LIMIT = 1 << 20


class CodexWrapperMissing(OrcaError):
    pass


def require_codex_wrapper(search_path=None):
    found = shutil.which("codex", path=search_path)
    if not found:
        raise CodexWrapperMissing("no 'codex' command on PATH; the wrapper that passes "
                                  f"{BYPASS_FLAG} is missing. Decision for the orchestrator.")
    target = os.path.realpath(found)
    try:
        with open(target, "rb") as handle:
            content = handle.read(READ_LIMIT)
    except OSError as error:
        raise CodexWrapperMissing(f"cannot read the 'codex' command at {found}: {error}. "
                                  "Decision for the orchestrator.") from error
    if BYPASS_FLAG.encode() not in content:
        raise CodexWrapperMissing(f"the 'codex' command at {found} does not pass {BYPASS_FLAG}; a Codex update may "
                                  "have replaced the wrapper. Restore it; Fleet holds the seat. "
                                  "Decision for the orchestrator.")
