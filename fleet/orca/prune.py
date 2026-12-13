import subprocess
import sys
from pathlib import PurePosixPath, PureWindowsPath

from fleet.github.checkout import git
from fleet.orca.failure import OrcaError


def checkout_path(orca, repo):
    remote = orca.environment not in (None, "local")
    if remote and not (PurePosixPath(repo).is_absolute() or PureWindowsPath(repo).is_absolute()):
        code, path = orca.terminal_output(
            ["python3", "-c", "import sys; from pathlib import Path; print(Path.home() / sys.argv[1])", repo],
            orca.timeout,
        )
        if code or not path:
            raise OrcaError("paired Orca could not resolve the checkout relative to the host's home")
        return path.rstrip("\r\n")
    return repo


def ticket_worktree(orca, repo, branch):
    listing = orca.call("worktree", "list", "--repo", f"path:{repo}", "--limit", "1000")
    if listing.get("truncated"):
        raise OrcaError("worktree list was truncated")
    matches = [row for row in listing.get("worktrees") or []
               if (row.get("branch") or "").removeprefix("refs/heads/") == branch]
    if len(matches) > 1:
        raise OrcaError(f"branch {branch} has multiple ticket worktrees", "selector_ambiguous")
    if not matches or matches[0].get("isMainWorktree") or not matches[0].get("path"):
        raise OrcaError(f"branch {branch} has no ticket worktree", None if matches else "selector_not_found")
    return matches[0]


def prepared_checkout(orca, repo):
    remote = orca.environment not in (None, "local")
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


def create_worktree(orca, create, branch, on_create, on_receipt):
    try:
        created = orca.call(*create)
    except OrcaError as error:
        if error.request is None:
            raise
        try:
            created = orca.call(*create, "--retry-request", error.request)
        except OrcaError as again:
            if again.code != "retry_not_replayable":
                raise
            return None
    if on_create and (worktree := created.get("worktree")) and (path := worktree.get("path")):
        on_create(path)
        actual = str(worktree.get("branch") or "").removeprefix("refs/heads/")
        if on_receipt:
            on_receipt(path, actual or branch, worktree.get("head"))
        if actual not in ("", branch):
            error = OrcaError(f"Orca allocated a different branch for {branch}")
            error.refused = True
            raise error
        return path
    return None
