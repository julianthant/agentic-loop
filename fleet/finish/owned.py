"""Remove only resources recorded for a finished ticket."""

import os
from dataclasses import replace
from functools import partial
from pathlib import Path

from fleet.finish import merged
from fleet.github.checkout import PINNED, GitTimeout, _credentials, ensure_commit, git
from fleet.github.client import GitHubError
from fleet.github.branches import worker_branch_problem
from fleet.orca import OrcaError
from fleet.orca.advisor import ADVISOR_MARKER, remove_checkout
from fleet.store import StoreError, open_project
from fleet.store.authors import COMMIT

HOSTLESS = {"pr", "remote_branch", "advisor"}
STATUS = ("status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none")
PROBE = """import os, sys
try:
    os.lstat(sys.argv[1])
except FileNotFoundError:
    print("absent")
else:
    print("present")
"""
ORDER = {"terminal": 0, "advisor": 1, "worktree": 2, "local_branch": 3, "remote_branch": 4, "pr": 5}


class OwnershipChanged(OrcaError):
    def __init__(self, reason):
        super().__init__(reason)
        self.refused = True


def clean_owned(project, issue, pull, orcas, down, *, act, reasons=None):
    repo = project.repository
    head = pull.get("head") or {}
    branch, sha = head.get("ref"), head.get("sha")
    if (not merged(pull) or ((head.get("repo") or {}).get("full_name") or "").casefold() != repo.casefold()
            or not branch or not sha or not COMMIT.fullmatch(sha) or worker_branch_problem(branch)
            or branch == project.base_branch
            or (pull.get("base") or {}).get("ref", project.base_branch) != project.base_branch):
        if reasons is not None:
            with open_project(project.database) as store:
                reasons.update({row: "the merged pull has no matching task head" for row in store.owned(issue)})
        return [("keep owned resources: the merged pull has no matching task head", True)]
    return remove_rows(project, issue, lambda row: (branch, sha), orcas, down, act=act, reasons=reasons)


def not_planned(ticket):
    return (ticket.get("state_reason") or ticket.get("stateReason") or "").lower() == "not_planned"


def branch_head(project, row, orcas, heads):
    if row.kind == "remote_branch":
        return heads.get(row.identity)
    if row.host not in orcas:
        raise OrcaError(f"host {row.host} is unavailable")
    orca = orcas[row.host]
    if row.kind == "local_branch":
        return local_head(project, orca, row)
    try:
        worktree = orca.call("worktree", "show", "--worktree", f"path:{row.identity}").get("worktree") or {}
    except OrcaError as error:
        if error.code == "selector_not_found":
            return None
        raise
    if (worktree.get("branch") or "").removeprefix("refs/heads/") != row.detail:
        raise OrcaError("worktree no longer matches the owned branch")
    return worktree.get("head") or ""


def unlanded(project, row, orcas, head, base=None):
    if not COMMIT.fullmatch(head):
        raise GitHubError("cannot verify branch head")
    remote = row.kind == "remote_branch"
    orca = None if remote else orcas[row.host]
    args = ("rev-list", "--count", f"{base or f'refs/remotes/origin/{project.base_branch}'}..{head}", "--")
    code, count = host_git(project, orca, row.host, *args)
    if code and remote:
        try:
            if not ensure_commit(project.root, head):
                raise GitHubError("cannot fetch the remote branch head for the unlanded count")
        except GitTimeout as error:
            raise GitHubError("checking the remote branch head timed out") from error
        code, count = host_git(project, orca, row.host, *args)
    if code or not count.strip().isdigit():
        raise GitHubError(f"cannot count commits outside origin/{project.base_branch}")
    if base is None and not int(count) and (current := getattr(project, "base_commit", None)):
        return unlanded(project, row, orcas, head, current)
    return int(count)


def checkout_exists(orca, path):
    if getattr(orca, "environment", None) in (None, "local"):
        try:
            os.lstat(path)
        except FileNotFoundError:
            return False
        return True
    code, output = orca.terminal_output(["python3", "-c", PROBE, path], orca.timeout)
    if code or output.strip() not in ("present", "absent"):
        raise OrcaError(f"cannot check whether {path} exists")
    return output.strip() == "present"


def worktree_block(project, orca, row, listed):
    if not listed:
        return "it still exists but Orca no longer lists it" if checkout_exists(orca, row.identity) else None
    code, changes = host_git(project, orca, row.host, "-C", row.identity, *STATUS)
    if code:
        return f"cannot read local changes: {changes}"
    return "it has local changes" if changes.strip() else None


def advisor_block(path):
    if not checkout_exists(None, path):
        return None
    if not all((Path(path) / name).is_file() for name in (ADVISOR_MARKER, ".git")):
        return "it is not marked for this advisor"
    code, changes = cleanup_git(path, *STATUS)
    if code:
        return f"cannot read local changes: {changes}"
    if any(line != f"?? {ADVISOR_MARKER}" for line in changes.splitlines()):
        return "it has local changes"
    code, count = cleanup_git(path, "rev-list", "--count", "HEAD", "--not", "--branches", "--remotes", "--tags")
    if code or not count.isdigit():
        return "cannot check its commits"
    return "it has commits on no branch" if int(count) else None


def advisor_head(path):
    if not checkout_exists(None, path):
        return None
    code, head = cleanup_git(path, "rev-parse", "--verify", "HEAD")
    if code or not COMMIT.fullmatch(head.strip()):
        raise GitHubError("cannot read the advisor checkout head")
    return head.strip()


def retained_work(project, issue, rows, heads, orcas, validated=None):
    retained = {}
    for row in rows:
        if row.kind not in ("worktree", "local_branch", "remote_branch", "advisor"):
            continue
        name = row.detail if row.kind == "worktree" else row.identity
        try:
            if row.kind == "advisor":
                if reason := advisor_block(row.identity):
                    retained[row.identity, row.kind] = (f"keep advisor {row.identity}: {reason}", True)
                elif validated is not None:
                    validated[row] = advisor_head(row.identity)
                continue
            head = branch_head(project, row, orcas, heads)
            if validated is not None:
                validated[row] = head
            if head is not None and (count := unlanded(project, row, orcas, head)):
                retained[name, head] = (f"#{issue} {name}: unlanded ({count} commit{'s' if count != 1 else ''})", False)
            elif row.kind == "worktree" and (reason := worktree_block(project, orcas[row.host], row, head is not None)):
                retained[row.identity, row.host] = (f"keep worktree {row.identity}: {reason}", True)
            elif row.kind != "remote_branch" and head is not None and head not in (row.head, heads.get(name)):
                reason = "its head is neither the recorded nor the published head"
                retained[row.identity, row.kind] = (f"keep {row.kind} {row.identity}: {reason}", True)
        except (GitHubError, OrcaError, OSError) as error:
            retained[name, row.kind] = (f"keep {row.kind} {name}: {error}", True)
    return list(retained.values())


def ledger_owners(project, issue, branches, validated=None):
    with open_project(project.database) as store:
        rows = store.owned()
        live = {lease.issue for lease in store.list_leases()}
    own = [row for row in rows if row.issue == issue]
    held = {(row.kind, row.host, row.identity) for row in validated or own if row.kind != "pr"}
    owners = {row.issue for row in rows if row.issue != issue
              and ((row.kind, row.host, row.identity) in held or owned_branch(row) in branches)}
    return owners, live, own


def owned_branch(row):
    if row.kind == "worktree":
        return row.detail
    return row.identity if row.kind in ("local_branch", "remote_branch") else None


def clean_abandoned(project, rows, heads, orcas, down, *, act, guard):
    issue = rows[0].issue
    changed = [(f"keep owned resources for #{issue}: its ownership or leases changed during the check", True)]
    with open_project(project.database) as store:
        if store.owned(issue) != rows:
            return changed
    if retained := retained_work(project, issue, rows, heads, orcas):
        return retained
    if not any(row.kind in ("worktree", "local_branch") for row in rows):
        return []
    branches = {owned_branch(row) for row in rows} - {None}
    verified, retired, validated, deleted = set(), [], {}, set()
    if retained := guard(verified) or retained_work(project, issue, rows, heads, orcas, validated):
        return retained

    def intact():
        owners, live, own = ledger_owners(project, issue, branches, rows)
        return (own == [row for row in rows if row not in retired] and owners <= verified
                and not (owners | {issue}) & live)

    if not intact():
        return changed

    def gone(row):
        return None if validated[row] is None or (row.host, row.identity) in deleted else "it disappeared"

    def drift(row):
        if row.kind == "advisor":
            return advisor_block(row.identity) or (None if advisor_head(row.identity) == validated[row]
                                                   else "its head moved")
        if row.kind not in ("worktree", "local_branch"):
            return None
        orca, expected = orcas[row.host], validated[row]
        if row.kind == "local_branch":
            if (head := local_head(project, orca, row)) is None:
                return gone(row)
            return None if head == expected else "its head moved"
        if expected is None:
            return "it appeared" if checkout_exists(orca, row.identity) else None
        code, head = host_git(project, orca, row.host, "-C", row.identity, "rev-parse", "--verify", "HEAD")
        if code or head.strip() != expected:
            return "its head moved"
        return worktree_block(project, orca, row, True)

    def confirm(row, absent=False):
        reason = "its ownership changed during cleanup"
        try:
            if row in rows and row not in retired:
                if moved := gone(row) if absent else drift(row):
                    reason = f"{row.kind} {row.identity} changed during cleanup: {moved}"
                elif intact():
                    return
        except StoreError as failure:
            reason = f"cannot recheck its ownership: {failure}"
        except (GitHubError, OrcaError, OSError) as failure:
            reason = f"cannot recheck {row.kind} {row.identity}: {failure}"
        raise OwnershipChanged(reason)

    def published(row):
        name = row.detail if row.kind == "worktree" else row.identity
        return name, heads.get(name)

    return remove_rows(project, issue, published, orcas, down, act=act, keep={"remote_branch", "pr"},
                       confirm=confirm, retired=retired, deleted=deleted)


def remove_rows(project, issue, proof, orcas, down, *, act, keep=frozenset(), reasons=None, exact=False,
                confirm=None, retired=None, deleted=None):
    with open_project(project.database) as store:
        rows = sorted((row for row in store.owned(issue) if row.kind not in keep),
                      key=lambda resource: ORDER[resource.kind])
        results, blocked, stopped = [], {}, None

        def retain(row, reason):
            if reasons is not None:
                reasons[row] = reason
            results.append((f"keep {row.kind} {row.identity}: {reason}", True))

        for row in rows:
            if stopped:
                retain(row, stopped)
                continue
            label = f"{row.kind} {row.identity}"
            if row.kind == "pr":
                if act and not any(failed for _, failed in results):
                    store.forget_owned(row)
                elif reasons is not None:
                    reasons[row] = "merge proof needed until cleanup finishes"
                continue
            if row.kind not in HOSTLESS and (row.host in down or row.host not in orcas):
                retain(row, f"host {row.host} is unavailable")
                continue
            if row.kind in ("worktree", "local_branch") and row.host in blocked:
                retain(row, blocked[row.host])
                continue
            try:
                if act:
                    target = replace(row, head=None) if exact and row.kind in ("local_branch", "worktree") else row
                    check = {"confirm": partial(confirm, row), "strict": True} if confirm else {}
                    removed = remove_one(project, orcas.get(row.host), target, *proof(row), **check)
                    if removed and deleted is not None:
                        deleted.add((row.host, row.detail))
                    if retired is None:
                        store.forget_owned(row)
                    elif store.retire_owned(row):
                        retired.append(row)
                    else:
                        stopped = "its ownership changed during cleanup"
                        results.append((f"removed {label}, but {stopped}", True))
                        continue
                results.append((f"{'removed' if act else 'would remove'} {label}", False))
            except (GitHubError, OrcaError, OSError) as error:
                if isinstance(error, OwnershipChanged) or (confirm and row.kind != "terminal"):
                    stopped = str(error)
                if row.kind == "terminal":
                    blocked.setdefault(row.host, f"terminal cleanup refused: {error}")
                retain(row, str(error))
        return results


def remove_one(project, orca, row, branch, sha, confirm=lambda: None, strict=False):
    from fleet.loop.run.ownership import guarded_close

    confirm()
    if row.kind == "terminal":
        guarded_close(orca, row.identity, dispatch=row.detail, database=project.database, host=row.host,
                      confirm=confirm)
    elif row.kind == "worktree":
        return remove_worktree(orca, project.repository, row, branch, sha, confirm, strict)
    elif row.kind == "local_branch":
        delete_local(project, orca, row, branch, sha, confirm, strict)
    elif row.kind == "advisor":
        remove_checkout(Path(row.identity))
    elif row.kind == "remote_branch":
        from fleet.finish.remote_branch import delete_remote

        delete_remote(project.root, row.identity, branch, sha)


def remove_worktree(orca, repo, row, branch, sha, confirm, strict=False):
    path, recorded_branch = row.identity, row.detail
    try:
        current = orca.call("worktree", "show", "--worktree", f"path:{path}").get("worktree") or {}
        if (current.get("isMainWorktree") or (current.get("projectId") or "").casefold() != f"github:{repo}".casefold()
                or (current.get("branch") or "").removeprefix("refs/heads/") != recorded_branch
                or not safe_ref(recorded_branch, current.get("head"), row.head, branch, sha)):
            raise OrcaError("worktree no longer matches the owned or finished head")
        confirm()
        orca.remove_unlaunched_worktree(path)
    except OrcaError as error:
        if error.code != "selector_not_found":
            raise
        if strict and checkout_exists(orca, path):
            raise OwnershipChanged(f"worktree {path} changed during cleanup: Orca no longer lists it") from error
        return False
    return True


def safe_ref(name, head, initial, merged_branch, merged_head):
    return bool(head) and (head == initial or (name, head) == (merged_branch, merged_head))


def cleanup_git(root, command, *args, authenticated=False):
    try:
        credentials = _credentials() if authenticated else ()
    except GitTimeout as error:
        raise GitHubError("git credential lookup timed out") from error
    try:
        return git(root, *credentials, *PINNED, command, *args)
    except GitTimeout as error:
        raise GitHubError(f"git {command} timed out") from error


def host_git(project, orca, host, *args):
    if getattr(orca, "environment", None) in (None, "local"):
        return cleanup_git(project.root, *args)
    checkout = project.hosts[host]
    script = "import os, sys; os.execvp('git', ['git', '-C', os.path.join(os.path.expanduser('~'), sys.argv[1]), *sys.argv[2:]])"
    return orca.terminal_output(["python3", "-c", script, checkout, *PINNED, *args], orca.timeout)


def local_head(project, orca, row):
    code, head = host_git(project, orca, row.host, "rev-parse", "--verify", "--quiet", f"refs/heads/{row.identity}")
    if code == 1 and not head.strip():
        return None
    if code or not COMMIT.fullmatch(head.strip()):
        raise GitHubError("cannot verify local branch head")
    return head.strip()


def delete_local(project, orca, row, branch, sha, confirm, strict=False):
    name = row.identity
    if worker_branch_problem(name) or name == project.base_branch:
        raise GitHubError("the owned local branch is outside task refs")

    head = local_head(project, orca, row)
    if head is None:
        if strict:
            confirm(absent=True)
        return
    if not safe_ref(name, head, row.head, branch, sha):
        raise GitHubError("local branch no longer matches the owned or finished head")
    delete = ("branch", "-d", "--", name)
    confirm()
    code, output = host_git(project, orca, row.host, *delete)
    if code and strict:
        if local_head(project, orca, row) != head:
            raise OwnershipChanged(f"local_branch {name} changed during cleanup: its head moved")
        upstream = ("-c", f"branch.{name}.remote=origin", "-c", f"branch.{name}.merge=refs/heads/{project.base_branch}")
        confirm()
        code, output = host_git(project, orca, row.host, *upstream, *delete)
    if code:
        raise GitHubError(f"local branch cleanup failed: {output}")

