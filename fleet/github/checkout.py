"""Fast-forwards a project's main checkout to the latest base branch."""

import subprocess

TIMEOUT = 120


def git(path, *args):
    reply = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                           timeout=TIMEOUT, check=False)
    return reply.returncode, reply.stdout.strip() or reply.stderr.strip()


def fast_forward(path, branch, run=git):
    """Return what happened as one line; never reset, stash or merge a non-fast-forward."""
    try:
        code, current = run(path, "rev-parse", "--abbrev-ref", "HEAD")
        if code:
            return f"skipped: not a git checkout: {current}"
        if current != branch:
            return f"skipped: on {current}, not {branch}"
        code, changes = run(path, "status", "--porcelain")  # ignored paths such as roadmap/ are not listed
        if code:
            return f"skipped: git status failed: {changes}"
        if changes:
            return "skipped: local changes"
        code, out = run(path, "fetch", "origin", branch)
        if code:
            return f"failed: fetch: {out}"
        code, out = run(path, "merge", "--ff-only", f"origin/{branch}")
        if code:
            return f"failed: merge --ff-only: {out}"
        return "up to date" if out.startswith("Already up to date") else "fast-forwarded"
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"failed: {type(error).__name__}: {error}"
