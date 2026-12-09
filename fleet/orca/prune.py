import subprocess
import sys
from pathlib import PurePosixPath, PureWindowsPath

from fleet.github.checkout import git
from fleet.orca.failure import OrcaError


def prepared_checkout(orca, repo):
    remote = orca.environment not in (None, "local")
    if remote and not (PurePosixPath(repo).is_absolute() or PureWindowsPath(repo).is_absolute()):
        code, path = orca.terminal_output(
            ["python3", "-c", "import sys; from pathlib import Path; print(Path.home() / sys.argv[1])", repo],
            orca.timeout,
        )
        if code or not path:
            raise OrcaError("paired Orca could not resolve the checkout relative to the host's home")
        repo = path.rstrip("\r\n")
    try:
        if remote:
            code, output = orca.terminal_output(["git", "-C", repo, "fetch", "--prune", "origin"], orca.timeout)
        else:
            code, output = git(repo, "fetch", "--prune", "origin")
        reason = f"git fetch --prune exited {code}: {output}" if code else None
    except (OSError, TimeoutError, subprocess.SubprocessError, OrcaError) as error:
        reason = f"{type(error).__name__}: {error}"
    if reason:
        emit = getattr(orca, "log", None) or (lambda line: print(line, file=sys.stderr))
        emit(f"fleet orca: prune of {repo} skipped: {reason}")
    return repo
