"""Where the last coder stopped: the journal tail, the branch's commits and the worktree state, for a new coder's brief."""

import json

from fleet import journal
from fleet.github.checkout import GitTimeout, git
from fleet.orca import OrcaError

COMMIT_LINES = 20

_REMOTE = """import json, subprocess, sys
from pathlib import Path
progress, worktree, base, count = sys.argv[1:5]
try:
    text = Path(progress).read_text(encoding="utf-8")
except (FileNotFoundError, UnicodeError):
    text = ""
def git(*args):
    try:
        reply = subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return [1, ""]
    return [reply.returncode, reply.stdout]
print(json.dumps({"progress": text, "log": git("log", "--oneline", "--no-decorate", "-n", count, base + "..HEAD"),
                  "status": git("status", "--porcelain")}))"""


UNREADABLE = (OrcaError, OSError, GitTimeout, ValueError, TypeError, KeyError)


def read_state(progress, worktree, base_branch, *, orca=None):
    base = f"origin/{base_branch}"
    return _remote(orca, progress, worktree, base) if orca is not None else _local(progress, worktree, base)


def resume_lines(progress, worktree, base_branch, *, orca=None, state=None):
    base = f"origin/{base_branch}"
    if state is None:
        try:
            state = read_state(progress, worktree, base_branch, orca=orca)
        except UNREADABLE:
            state = {}
    tail = journal.tail(state.get("progress", ""))
    lines = ["Where the last session stopped, from its journal in progress.md:", *tail] if tail else [
        "progress.md has no journal lines yet."]
    if worktree is None:
        return lines
    (log_code, log), (status_code, status) = state.get("log", (1, "")), state.get("status", (1, ""))
    if log_code or status_code:
        return [*lines, "The branch's commits and the worktree state could not be read; check them with git."]
    commits = log.strip().splitlines()
    lines += ([f"Commits on this branch beyond {base}:", *commits] if commits
              else [f"This branch has no commits beyond {base}."])
    changed = len(status.strip().splitlines())
    lines.append(f"The worktree has uncommitted changes in {changed} paths; inspect them before continuing."
                 if changed else "The worktree has no uncommitted changes.")
    return lines


def _local(progress, worktree, base):
    try:
        text = progress.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    if worktree is None:
        return {"progress": text}
    return {"progress": text,
            "log": git(worktree, "log", "--oneline", "--no-decorate", "-n", str(COMMIT_LINES), f"{base}..HEAD"),
            "status": git(worktree, "status", "--porcelain")}


def _remote(orca, progress, worktree, base):
    code, output = orca.terminal_output(["python3", "-c", _REMOTE, str(progress), str(worktree or ""), base,
                                         str(COMMIT_LINES)], timeout=30)
    if code:
        raise OrcaError("the remote worker's journal could not be read")
    state = json.loads(output)
    if not isinstance(state, dict):
        raise ValueError("the remote journal reply is not an object")
    return state
