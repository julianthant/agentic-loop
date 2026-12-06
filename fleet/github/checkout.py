"""Fast-forwards a project's main checkout to the latest base branch."""

import subprocess
from pathlib import Path

TIMEOUT = 120


def git(path, *args):
    reply = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                           timeout=TIMEOUT, check=False)
    return reply.returncode, reply.stdout.strip() or reply.stderr.strip()


def _off_branch(path, branch, run):
    """Why HEAD is not the base branch, or None; the full ref, since a same-named tag changes the short name."""
    code, head = run(path, "symbolic-ref", "--quiet", "HEAD")
    if not code and head == f"refs/heads/{branch}":
        return None
    return f"on {head.removeprefix('refs/heads/') if not code else 'a detached HEAD'}, not {branch}"


def _skip_reason(path, branch, run):
    """Why the checkout must be left alone, or None; ignored paths such as roadmap/ are not listed."""
    if reason := _off_branch(path, branch, run):
        return reason
    code, changes = run(path, "status", "--porcelain", "--untracked-files=all",
                        "--ignore-submodules=none")
    if code:
        return f"git status failed: {changes}"
    if changes:
        return "local changes"
    # The status scan can be slow: read the branch again, so a switch made during it is not merged over.
    return _off_branch(path, branch, run)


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
        # An explicit refspec with an empty refmap: remote.origin.fetch could leave origin/<branch> stale
        # or force-update another local branch it maps the base to.
        tracking = f"refs/remotes/origin/{branch}"
        code, out = run(path, "fetch", "--refmap=", "origin", f"+refs/heads/{branch}:{tracking}")
        if code:
            return f"failed: fetch: {out}"
        # The fetch can take minutes: look again, so a branch switch or edit made meanwhile is not merged over.
        if reason := _skip_reason(path, branch, run):
            return f"skipped: {reason}"
        # Clear the branch's mergeOptions and name the strategy, so a --squash or -s ours setting cannot apply.
        code, out = run(path, "-c", f"branch.{branch}.mergeOptions=", "merge", "--ff-only", "--no-squash",
                        "--no-autostash", "--no-overwrite-ignore", "--strategy=ort", tracking)
        if code:
            return f"failed: merge --ff-only: {out}"
        return "up to date" if out.startswith("Already up to date") else "fast-forwarded"
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"failed: {type(error).__name__}: {error}"
