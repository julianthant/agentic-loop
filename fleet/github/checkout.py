"""Fast-forwards a project's main checkout to the latest base branch."""

import os
import subprocess
from pathlib import Path

TIMEOUT = 120
# Hooks and the fetch and merge settings a user or repository can set, pinned for every fetch and merge.
PINNED = ("-c", "core.hooksPath=/dev/null", "-c", "merge.verifySignatures=false", "-c", "submodule.recurse=false",
          "-c", "fetch.recurseSubmodules=false")


def _credentials():
    """The user's credential settings as -c pairs: the only system or global config a fetch keeps."""
    reply = subprocess.run(["git", "config", "--null", "--get-regexp", r"^credential\."], capture_output=True,
                           text=True, timeout=TIMEOUT, check=False)
    # Each record is key, newline, value; a value may itself hold newlines, and a bare key means true.
    return [part for record in reply.stdout.split("\0") if record.startswith("credential.")
            for part in ("-c", record.replace("\n", "=", 1))]


def git(path, *args):
    """Run git in path with system and global config ignored, so only the repository's own config applies."""
    if "fetch" in args:
        args = (*_credentials(), *args)
    env = {**os.environ, "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    reply = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                           timeout=TIMEOUT, check=False, env=env)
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
        code, out = run(path, *PINNED, "fetch", "--refmap=", "--no-tags", "--no-recurse-submodules", "origin",
                        f"+refs/heads/{branch}:{tracking}")
        if code:
            return f"failed: fetch: {out}"
        # The fetch can take minutes: look again, so a branch switch or edit made meanwhile is not merged over.
        if reason := _skip_reason(path, branch, run):
            return f"skipped: {reason}"
        # Clear the branch's mergeOptions and name the strategy, so a --squash or -s ours setting cannot apply.
        code, out = run(path, *PINNED, "-c", f"branch.{branch}.mergeOptions=", "merge", "--ff-only", "--no-squash",
                        "--no-autostash", "--no-overwrite-ignore", "--strategy=ort", tracking)
        if code:
            return f"failed: merge --ff-only: {out}"
        return "up to date" if out.startswith("Already up to date") else "fast-forwarded"
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"failed: {type(error).__name__}: {error}"
