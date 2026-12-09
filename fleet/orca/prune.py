import subprocess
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
            orca.terminal_output(["git", "-C", repo, "fetch", "--prune", "origin"], orca.timeout)
        else:
            git(repo, "fetch", "--prune", "origin")
    except (OSError, TimeoutError, subprocess.SubprocessError, OrcaError):
        pass
    return repo
