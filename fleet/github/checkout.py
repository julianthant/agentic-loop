"""Fast-forwards a project's main checkout to the latest base branch."""

import subprocess
from pathlib import Path

TIMEOUT = 120


def git(path, *args):
    reply = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                           timeout=TIMEOUT, check=False)
    return reply.returncode, reply.stdout.strip() or reply.stderr.strip()


def _skip_reason(path, branch, run):
    """Why the checkout must be left alone, or None; ignored paths such as roadmap/ are not listed."""
    code, current = run(path, "rev-parse", "--abbrev-ref", "HEAD")
    if code:
        return f"not a git checkout: {current}"
    if current != branch:
        return f"on {current}, not {branch}"
    code, changes = run(path, "status", "--porcelain", "--untracked-files=all",
                        "--ignore-submodules=none")
    if code:
        return f"git status failed: {changes}"
    if changes:
        return "local changes"
    # The status scan can be slow: read the branch again, so a switch made during it is not merged over.
    code, current = run(path, "rev-parse", "--abbrev-ref", "HEAD")
    return None if not code and current == branch else f"on {current}, not {branch}"


def fast_forward(path, branch, run=git):
    """Return what happened as one line; never reset, stash or merge a non-fast-forward."""
    try:
        # An ignored folder inside another checkout would make git act on that parent checkout.
        code, top = run(path, "rev-parse", "--show-toplevel")
        if code:
            return f"skipped: not a git checkout: {top}"
        if Path(top).resolve() != Path(path).resolve():
            return f"skipped: {path} is inside the checkout at {top}"
        if reason := _skip_reason(path, branch, run):
            return f"skipped: {reason}"
        # An explicit refspec: a narrow remote.origin.fetch would otherwise leave origin/<branch> stale.
        tracking = f"refs/remotes/origin/{branch}"
        code, out = run(path, "fetch", "origin", f"+refs/heads/{branch}:{tracking}")
        if code:
            return f"failed: fetch: {out}"
        # The fetch can take minutes: look again, so a branch switch or edit made meanwhile is not merged over.
        if reason := _skip_reason(path, branch, run):
            return f"skipped: {reason}"
        code, out = run(path, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", tracking)
        if code:
            return f"failed: merge --ff-only: {out}"
        return "up to date" if out.startswith("Already up to date") else "fast-forwarded"
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"failed: {type(error).__name__}: {error}"
