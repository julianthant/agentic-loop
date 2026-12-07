"""Remove only resources recorded for a merged ticket."""

from pathlib import Path

from fleet.github.checkout import PINNED, _credentials, git
from fleet.github.client import GitHubError
from fleet.github.tickets import task_branch_problem
from fleet.orca import OrcaError
from fleet.orca.advisor import remove_checkout
from fleet.store import open_project

HOSTLESS = {"pr", "remote_branch", "advisor"}
ORDER = {"terminal": 0, "advisor": 1, "worktree": 2, "remote_branch": 3, "pr": 4}


def clean_owned(project, issue, pull, orcas, down, *, act):
    repo = project.repository
    head = pull.get("head") or {}
    branch, sha = head.get("ref"), head.get("sha")
    if ((head.get("repo") or {}).get("full_name", "").casefold() != repo.casefold()
            or not branch or not sha or task_branch_problem(branch) or branch == project.base_branch):
        return [("keep owned resources: the merged pull has no matching task head", True)]
    with open_project(project.database) as store:
        rows = sorted(store.owned(issue), key=lambda resource: ORDER[resource.kind])
        results, unavailable = [], set(down)
        for row in rows:
            label = f"{row.kind} {row.identity}"
            if row.kind == "pr":
                if act and not any(failed for _, failed in results) and row.identity == str(pull["number"]):
                    store.forget_owned(row)
                continue
            if row.kind not in HOSTLESS and (row.host in unavailable or row.host not in orcas):
                results.append((f"keep {label}: host {row.host} is unavailable", True))
                continue
            try:
                if act:
                    remove_one(project, orcas.get(row.host), row, branch, sha)
                    store.forget_owned(row)
                results.append((f"{'removed' if act else 'would remove'} {label}", False))
            except (GitHubError, OrcaError, OSError) as error:
                if row.kind == "terminal":
                    unavailable.add(row.host)
                results.append((f"keep {label}: {error}", True))
        return results


def remove_one(project, orca, row, branch, sha):
    if row.kind == "terminal":
        orca.close_terminal(row.identity)
    elif row.kind == "worktree":
        remove_worktree(orca, project.repository, row.identity, row.detail, branch, sha)
    elif row.kind == "advisor":
        remove_checkout(Path(row.identity))
    elif row.kind == "remote_branch":
        if row.identity != branch:
            raise GitHubError("the owned branch does not match the merged pull")
        delete_remote(project.root, branch, sha)


def remove_worktree(orca, repo, path, recorded_branch, branch, sha):
    try:
        current = orca.call("worktree", "show", "--worktree", f"path:{path}").get("worktree") or {}
    except OrcaError as error:
        if error.code == "selector_not_found":
            return
        raise
    if (current.get("isMainWorktree") or (current.get("projectId") or "").casefold() != f"github:{repo}".casefold()
            or (current.get("branch") or "").removeprefix("refs/heads/") != recorded_branch
            or recorded_branch != branch or current.get("head") != sha):
        raise OrcaError("worktree no longer matches the merged task head")
    try:
        orca.remove_unlaunched_worktree(path)
    except OrcaError as error:
        if error.code != "selector_not_found":
            raise


def delete_remote(root, branch, sha):
    ref = f"refs/heads/{branch}"
    code, output = git(root, *_credentials(), *PINNED, "ls-remote", "--refs", "origin", ref)
    if code:
        raise GitHubError(f"remote branch proof failed: {output}")
    if not output:
        return
    if output.split() != [sha, ref]:
        raise GitHubError("remote branch moved after merge")
    code, output = git(root, *_credentials(), *PINNED, "push", "--recurse-submodules=no",
                       f"--force-with-lease={ref}:{sha}", "origin", f":{ref}")
    if code:
        raise GitHubError(f"remote branch cleanup failed: {output}")
