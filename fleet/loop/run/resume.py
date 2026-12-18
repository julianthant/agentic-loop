"""Where the last coder stopped, standing rulings and acceptance status for coder briefs."""

import json

from fleet import journal
from fleet.github.checkout import GitTimeout, git
from fleet.loop.proof import COMMIT
from fleet.orca import OrcaError
from fleet.ticket_contract import acceptance_items

COMMIT_LINES = 20

_REMOTE = r"""import json, re, subprocess, sys
from pathlib import Path
progress, worktree, base, count = sys.argv[1:5]
try:
    text = Path(progress).read_text(encoding="utf-8")
except FileNotFoundError:
    text = ""
except (OSError, UnicodeError):
    text = None
def git(*args):
    try:
        reply = subprocess.run(["git", "-C", worktree, *args], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return [1, ""]
    return [reply.returncode, reply.stdout]
verified = None
if worktree and text is not None and git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")[0] == 0:
    verified, seen, inside = [], set(), False
    for line in text.splitlines():
        if line.startswith("#"):
            inside = bool(re.fullmatch(r"#+\s*ruling map\s*", line.strip(), re.IGNORECASE))
        elif inside:
            for token in re.findall(r"\b[0-9a-f]{10,40}\b", line):
                if token not in seen:
                    seen.add(token)
                    if git("merge-base", "--is-ancestor", token, "HEAD")[0] == 0:
                        verified.append(token)
print(json.dumps({"progress": text, "log": git("log", "--oneline", "--no-decorate", "-n", count, base + "..HEAD"),
                  "status": git("status", "--porcelain"), "verified_commits": verified}))"""


UNREADABLE = (OrcaError, OSError, GitTimeout, ValueError, TypeError, KeyError)


def read_progress(progress):
    try:
        return progress.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        return None


def read_state(progress, worktree, base_branch, *, orca=None):
    base = f"origin/{base_branch}"
    return _remote(orca, progress, worktree, base) if orca is not None else _local(progress, worktree, base)


def _commit_checker(worktree, state):
    if state is not None and "verified_commits" in state:
        verified = state["verified_commits"]
        if not isinstance(verified, list):
            return lambda _token: None
        known = set(verified)
        return lambda token: token in known
    if worktree is None:
        return lambda _token: None
    head_ok = None
    cache = {}

    def on_branch(token):
        nonlocal head_ok
        if token in cache:
            return cache[token]
        if head_ok is None:
            try:
                head_ok = git(worktree, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")[0] == 0
            except (OSError, GitTimeout):
                head_ok = False
        if not head_ok:
            return None
        try:
            result = git(worktree, "merge-base", "--is-ancestor", token, "HEAD")[0] == 0
        except (OSError, GitTimeout):
            return None
        cache[token] = result
        return result

    return on_branch


def _map_target(target, on_branch):
    if any(journal.usable_link(link) for link in journal.LINK.findall(target)):
        return "mapped", "mapped: link"
    tokens = COMMIT.findall(target)
    if not tokens:
        return "unmapped", "unknown: unmapped"
    unverified = False
    for token in tokens:
        verdict = on_branch(token)
        if verdict is True:
            return "mapped", f"mapped: {token[:10]}"
        if verdict is None:
            unverified = True
    if unverified:
        return "unverified", "unknown: unverified commit"
    return "off_branch", "unknown: commit not on branch"


def standing_ruling_lines(comments, progress_text, entries, since, on_branch, *, grouped=False):
    listed = journal.trusted_rulings(comments)
    if not listed:
        if grouped:
            return ["Standing rulings: none on leader issue (check sibling issues via tracking)."]
        return ["Standing rulings: none."]
    if progress_text is None:
        return [
            f"Standing rulings ({len(listed)}; map status unknown — progress.md not read):",
            *(f"- Ruling {number} [status unknown]: {journal.summary(journal.ruling_text(row))}"
              for number, row in enumerate(listed, 1)),
        ]
    rows, pending = [], 0
    for number, row in enumerate(listed, 1):
        needs_map = journal.ruling_since(row, since)
        kind, detail = _map_target(entries.get(("Ruling", number), ""), on_branch)
        if needs_map:
            if kind == "mapped":
                tag = detail
            else:
                pending += 1
                tag = "map required" if kind == "unmapped" else f"map required; {detail}"
        else:
            tag = f"before last handback; {detail}" if kind == "mapped" else "before last handback"
        rows.append(f"- Ruling {number} [{tag}]: {journal.summary(journal.ruling_text(row))}")
    scope = " since last handback" if since is not None else ""
    return [f"Standing rulings ({len(listed)}; {pending} unmapped{scope}):", *rows]


def acceptance_status_lines(body, progress_text, entries, on_branch, *, grouped=False):
    items = acceptance_items(body)
    if not items:
        if grouped:
            return ["Acceptance status: unknown (no Acceptance: items listed in leader issue body; "
                    "check all grouped issues via tracking)."]
        return ["Acceptance status: unknown (no Acceptance: items listed in issue body)."]
    if progress_text is None:
        lines = [
            f"Acceptance status (0 of {len(items)} mapped in ## Ruling map; {len(items)} unknown — progress.md not read):",
            *(f"- Acceptance {number} [unknown]: {journal.summary(text)}" for number, text in enumerate(items, 1)),
        ]
    else:
        rows, mapped_count = [], 0
        for number, text in enumerate(items, 1):
            kind, detail = _map_target(entries.get(("Acceptance", number), ""), on_branch)
            if kind == "mapped":
                mapped_count += 1
            rows.append(f"- Acceptance {number} [{detail}]: {journal.summary(text)}")
        unknown_count = len(items) - mapped_count
        tail = f"{unknown_count} unknown" if unknown_count else "pass status unknown"
        lines = [f"Acceptance status ({mapped_count} of {len(items)} mapped in ## Ruling map; {tail}):", *rows]
    if grouped:
        lines.append("Grouped ticket: check sibling issues' acceptance items and rulings via tracking.")
    return lines


def status_lines(info, *, state=None, progress=None, worktree=None):
    if state is not None:
        progress_text = state.get("progress")
    elif progress is not None:
        progress_text = read_progress(progress)
    else:
        progress_text = None
    entries = journal.ruling_map(progress_text) if progress_text is not None else {}
    handback = journal.last_handback(progress_text) if progress_text is not None else None
    since = handback[0] if handback is not None else None
    on_branch = _commit_checker(worktree, state)
    grouped = bool(info.plan and len(info.plan.get("issues", ())) > 1)
    return [
        *standing_ruling_lines(info.comments, progress_text, entries, since, on_branch, grouped=grouped),
        *acceptance_status_lines(info.body, progress_text, entries, on_branch, grouped=grouped),
    ]


def resume_lines(progress, worktree, base_branch, *, orca=None, state=None):
    base = f"origin/{base_branch}"
    if state is None:
        try:
            state = read_state(progress, worktree, base_branch, orca=orca)
        except UNREADABLE:
            state = {}
    tail = journal.tail(state.get("progress") or "")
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
