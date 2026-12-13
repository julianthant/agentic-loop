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


class WorktreeDrift(OrcaError):
    def __init__(self, issue, branch, checked_out, paths):
        super().__init__(f"#{issue} expects {branch}, but its ticket worktree {', '.join(paths)} is on "
                         f"{', '.join(checked_out)}", "branch_drift")
        self.issue, self.branch, self.checked_out, self.paths = issue, branch, tuple(checked_out), tuple(paths)


def ticket_worktree(orca, repo, branch, issue=None):
    listing = orca.call("worktree", "list", "--repo", f"path:{repo}", "--limit", "1000")
    if listing.get("truncated"):
        raise OrcaError("worktree list was truncated")
    rows = listing.get("worktrees") or []
    matches = [row for row in rows if checked_out(row) == branch]
    if len(matches) > 1:
        raise OrcaError(f"branch {branch} has multiple ticket worktrees", "selector_ambiguous")
    drifted = [row for row in rows if issue is not None and row.get("linkedIssue") == issue
               and not row.get("isMainWorktree") and row.get("path")]
    if drifted and not matches:
        raise WorktreeDrift(issue, branch, [checked_out(row) or "a detached head" for row in drifted],
                            [row["path"] for row in drifted])
    if not matches or matches[0].get("isMainWorktree") or not matches[0].get("path"):
        raise OrcaError(f"branch {branch} has no ticket worktree", None if matches else "selector_not_found")
    return matches[0]


def checked_out(row):
    return (row.get("branch") or "").removeprefix("refs/heads/")


def shown_worktree(orca, path, purpose):
    row = orca.call("worktree", "show", "--worktree", f"path:{path}").get("worktree")
    if not isinstance(row, dict):
        raise OrcaError(f"{path} {purpose}: worktree show returned no worktree")
    return row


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
    worktree = created.get("worktree") or {}
    if not (path := worktree.get("path")):
        return None
    actual = checked_out(worktree)

    def record():
        if on_create:
            on_create(path)
            if on_receipt:
                on_receipt(path, actual or branch, worktree.get("head"))

    if actual not in ("", branch):
        error = OrcaError(f"Orca allocated a different branch for {branch}")
        error.refused = True
        try:
            orca.remove_unlaunched_worktree(path)
        except OrcaError as removal:
            record()
            raise error from removal
        raise error
    record()
    return path if on_create else None
