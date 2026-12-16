from fleet.finish import merged as merged_pull
from fleet.finish.owned import cleanup_git
from fleet.github.tickets import task_branch_problem
from fleet.orca import OrcaError


def worktree_listing(orca):
    listing = orca.call("worktree", "list", "--limit", "1000")
    if listing.get("truncated"):
        raise OrcaError("worktree list was truncated")
    return listing


def worktree_leftovers(orca, repo, pulls, heads, branch=None, listing=None):
    merged = {}
    for pull in pulls:
        head = pull.get("head") or {}
        if merged_pull(pull) and ((head.get("repo") or {}).get("full_name") or "").casefold() == repo.casefold():
            if head.get("ref") and head.get("sha"):
                merged.setdefault(head["ref"], set()).add(head["sha"])
    listing = listing or worktree_listing(orca)
    rows = []
    for worktree in listing.get("worktrees") or []:
        name = (worktree.get("branch") or "").removeprefix("refs/heads/")
        if (worktree.get("isMainWorktree") or name not in merged or branch not in (None, name)
                or (worktree.get("projectId") or "").casefold() != f"github:{repo}".casefold()):
            continue
        head = worktree.get("head") or ""
        rows.append({"path": worktree["path"], "branch": name, "head": head,
                     "proven": bool(head) and (head in merged[name] or heads.get(name) == head)})
    return rows


def unmerged_worktrees(listing, repo, skip, base, branch=None):
    for worktree in listing.get("worktrees") or []:
        name = (worktree.get("branch") or "").removeprefix("refs/heads/")
        if (worktree.get("isMainWorktree") or not name or name == base or name in skip
                or task_branch_problem(name) or branch not in (None, name)
                or (worktree.get("projectId") or "").casefold() != f"github:{repo}".casefold()):
            continue
        yield {"path": worktree["path"], "branch": name, "head": worktree.get("head") or ""}


def unlanded_work(path, branch, base):
    code, count = cleanup_git(path, "rev-list", "--count", "HEAD", f"refs/heads/{branch}",
                              f"^refs/remotes/origin/{base}", "--")
    if code or not count.isdigit():
        return f"cannot compare {branch} with origin/{base}"
    if int(count):
        return f"{branch} has {count} commit{'s' if count != '1' else ''} beyond origin/{base}"
    code, changes = cleanup_git(path, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")
    if code:
        return f"cannot read local changes: {changes}"
    return "it has local changes" if changes else None


def clean_worktrees(orca, rows, *, act):
    results = []
    for row in rows:
        path, branch = row["path"], row["branch"]
        if row.get("keep"):
            results.append((f"keep {path}: {row['keep']}", True))
        elif not row["proven"]:
            results.append((f"keep {path}: head {row['head'][:7]} of {branch} is not on GitHub", True))
        elif not act:
            results.append((f"would remove {path} and branch {branch}", False))
        else:
            try:
                orca.call("worktree", "rm", "--worktree", f"path:{path}", "--delete-branch")
                results.append((f"removed {path} and branch {branch}", False))
            except OrcaError as error:
                results.append((f"keep {path}: {error}", True))
    return results
