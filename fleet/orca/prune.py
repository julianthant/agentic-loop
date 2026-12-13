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


def branch_refs(orca, repo, branch):
    found = {}
    for name, ref in (("local", f"refs/heads/{branch}"), ("remote", f"refs/remotes/origin/{branch}")):
        argv = ("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        try:
            if orca.environment in (None, "local"):
                code, output = git(repo, *argv)
            else:
                code, output = orca.terminal_output(["git", "-C", repo, *argv], orca.timeout)
        except (OSError, TimeoutError, subprocess.SubprocessError, OrcaError):
            code, output = None, ""
        found[name] = "unknown" if code not in (0, 1) else output.strip() if code == 0 else "none"
    return found


def allocation_refusal(allocation):
    error = OrcaError(f"Orca allocated a different branch for {allocation['requested']}: "
                      f"requested {allocation['requested']}, allocated {allocation['allocated']}, "
                      f"local ref {allocation['local']}, remote ref {allocation['remote']}, "
                      f"request {allocation['request']}")
    error.refused = True
    error.allocation = allocation
    return error


def create_worktree(orca, repo, branch, base, issue, on_create, on_receipt):
    create = ("worktree", "create", "--repo", f"path:{repo}", "--name", branch, "--branch", branch,
              "--base-branch", base, "--no-parent", "--setup", "skip", "--issue", str(issue))
    try:
        created, request = orca.call(*create, envelope=True)
    except OrcaError as error:
        if error.request is None:
            raise
        request = error.request
        try:
            created = orca.call(*create, "--retry-request", request)
        except OrcaError as again:
            if again.code != "retry_not_replayable":
                raise
            return None
    if (worktree := created.get("worktree")) and (path := worktree.get("path")):
        if on_create:
            on_create(path)
        actual = str(worktree.get("branch") or "").removeprefix("refs/heads/")
        if on_receipt:
            on_receipt(path, actual or branch, worktree.get("head"))
        if actual not in ("", branch):
            raise allocation_refusal({"requested": branch, "allocated": actual,
                                      **branch_refs(orca, repo, branch), "request": request or "none"})
        if on_create:
            return path
    return None
