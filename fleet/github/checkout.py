"""Fast-forwards a project's main checkout to the latest base branch."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from fleet.store.authors import COMMIT

TIMEOUT = 120
GitTimeout = subprocess.TimeoutExpired
PINNED = ("-c", "core.hooksPath=/dev/null", "-c", "merge.verifySignatures=false", "-c", "submodule.recurse=false",
          "-c", "fetch.recurseSubmodules=false")


@dataclass(frozen=True)
class PullResult:
    state: str
    behind: bool = False


def _credentials():
    """The user's credential settings as -c pairs: the only system or global config a fetch keeps."""
    reply = subprocess.run(["git", "config", "--null", "--get-regexp", r"^credential\."], capture_output=True,
                           text=True, timeout=TIMEOUT, check=False)
    return [part for record in reply.stdout.split("\0") if record.startswith("credential.")
            for part in ("-c", record.replace("\n", "=", 1))]


def git(path, *args, git_env=None):
    """Run git in path with system and global config ignored, so only the repository's own config applies."""
    if "fetch" in args:
        args = (*_credentials(), *args)
    env = os.environ.copy()
    if git_env is not None:
        env = {key: value for key, value in env.items() if not key.startswith("GIT_")}
        env.update(git_env)
    env.update(LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    reply = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                           timeout=TIMEOUT, check=False, env=env)
    stdout, stderr = reply.stdout.strip(), reply.stderr.strip()
    return reply.returncode, (stderr or stdout) if reply.returncode else (stdout or stderr)


def ensure_commit(root, sha):
    if not COMMIT.fullmatch(sha or ""):
        return False
    if not git(root, "cat-file", "-e", f"{sha}^{{commit}}")[0]:
        return True
    return not git(root, *PINNED, "fetch", "--no-write-fetch-head", "--no-tags", "--refmap=", "origin", sha)[0]


@dataclass(frozen=True)
class RefMove:
    old: str
    new: str
    at: int
    message: str


@dataclass(frozen=True)
class Checkout:
    top: Path
    common: Path
    branch: str
    head: str
    clean: bool
    head_log: tuple[RefMove, ...]
    branch_log: tuple[RefMove, ...]


REF_MOVE = re.compile(r"([0-9a-f]{40}) ([0-9a-f]{40}) [^\t]*> (\d+) [+-]\d{4}(?:\t(.*))?")


def _ref_log(path, ref):
    code, where = git(path, "rev-parse", "--path-format=absolute", "--git-path", f"logs/{ref}", git_env={})
    if code:
        return ()
    try:
        moves = [REF_MOVE.fullmatch(line) for line in Path(where).read_text(encoding="utf-8").splitlines()]
    except (OSError, UnicodeDecodeError):
        return ()
    if not all(moves):
        return ()
    return tuple(RefMove(move[1], move[2], int(move[3]), move[4] or "") for move in moves)


def common_directory(path):
    code, common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir", git_env={})
    return None if code else Path(common).resolve()


def read_checkout(path):
    common = common_directory(path)
    commands = (("rev-parse", "--show-toplevel"),
                ("symbolic-ref", "--quiet", "HEAD"), ("rev-parse", "--verify", "HEAD"),
                ("--no-optional-locks", "status", "--porcelain"))
    replies = [git(path, *command, git_env={}) for command in commands]
    if common is None or any(code for code, _ in replies):
        return None
    top, ref, head, changes = (output for _, output in replies)
    return Checkout(Path(top).resolve(), common, ref.removeprefix("refs/heads/"), head, not changes,
                    _ref_log(path, "HEAD"), _ref_log(path, ref))


def contains_commit(path, base, commit):
    code, _ = git(path, "merge-base", "--is-ancestor", commit, base, git_env={})
    return {0: True, 1: False}.get(code)


def _off_branch(path, branch, run):
    """Why HEAD is not the base branch, or None; the full ref, since a same-named tag changes the short name."""
    code, head = run(path, "symbolic-ref", "--quiet", "HEAD")
    if not code and head == f"refs/heads/{branch}":
        return None
    return f"on {head.removeprefix('refs/heads/') if not code else 'a detached HEAD'}, not {branch}"


def _skip_reason(path, branch, run):
    if reason := _off_branch(path, branch, run):
        return reason
    code, changes = run(path, "status", "--porcelain", "--untracked-files=no",
                        "--ignore-submodules=none")
    if code:
        return f"git status failed: {changes}"
    if changes:
        return "local changes"
    return _off_branch(path, branch, run)


def fast_forward(path, branch, run=git):
    """Refresh the base and fast-forward when safe, reporting whether a blocked base is behind."""
    tracking = f"refs/remotes/origin/{branch}"

    def blocked(state):
        code, _ = run(path, "merge-base", "--is-ancestor", tracking, f"refs/heads/{branch}")
        return PullResult(state, behind=code == 1)

    try:
        code, top = run(path, "rev-parse", "--show-toplevel")
        if code:
            return PullResult(f"skipped: not a git checkout: {top}")
        if Path(top).resolve() != Path(path).resolve():
            return PullResult(f"skipped: {path} is inside the checkout at {top}")
        reason = _skip_reason(path, branch, run)
        code, out = run(path, *PINNED, "fetch", "--refmap=", "--no-tags", "--no-recurse-submodules", "origin",
                        f"+refs/heads/{branch}:{tracking}")
        if reason:
            return blocked(f"skipped: {reason}")
        if code:
            return blocked(f"failed: fetch: {out}")
        if reason := _skip_reason(path, branch, run):
            return blocked(f"skipped: {reason}")
        code, out = run(path, *PINNED, "-c", f"branch.{branch}.mergeOptions=", "merge", "--ff-only", "--no-squash",
                        "--no-autostash", "--no-overwrite-ignore", "--strategy=ort", tracking)
        if code:
            return blocked(f"failed: merge --ff-only: {out}")
        return PullResult("up to date" if out.startswith("Already up to date") else "fast-forwarded")
    except (OSError, GitTimeout) as error:
        return PullResult(f"failed: {type(error).__name__}: {error}")
