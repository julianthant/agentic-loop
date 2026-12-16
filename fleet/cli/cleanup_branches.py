"""The last `fleet cleanup` pass: branches left by tickets closed without a merge."""

import re
from pathlib import Path
from types import SimpleNamespace

from fleet.cli import cleanup
from fleet.cli.track import TrackingError
from fleet.finish import merged
from fleet.finish.branches import (
    LOCAL, REMOTE, base_head, branch_heads, bundle_path, checkouts, delete_branch, descends, local_branches,
    save_bundle, unique_commits,
)
from fleet.finish.owned import checkout_exists, owned_branch
from fleet.finish.remote_branch import remote_head
from fleet.github.client import GitHubError
from fleet.loop.run.advisor import advisor_lock
from fleet.orca import OrcaError
from fleet.store import StoreError, open_project

ERRORS = (cleanup.ConfigError, GitHubError, OrcaError, StoreError, TrackingError, OSError)


def clean_branches(args, project, listing, pulls, heads, earlier):
    try:
        root = Path(checkouts(project.root)[0][0])
        project = SimpleNamespace(**vars(project) | {
            "root": root, "database": root / "roadmap" / "project.sqlite3", "listing": listing})
        rows = ledger(project)
        project.host = cleanup.load_machine()["accounts"].get("local_host", "local") if rows else None
        names = heads.keys() | local_branches(root).keys() | {owned_branch(row) for row in rows} - {None}
    except ERRORS as error:
        return [(f"keep task branches: {error}", True)]
    landed, proposed = merged_branches(pulls), open_branches(pulls)
    find_owner, results = cleanup.owner_finder(args), []
    for branch in sorted(names):
        if (not branch.startswith("task/") or branch in project.protected or branch in landed
                or args.branch not in (None, branch)):
            continue
        try:
            if reported(project, branch, branch in proposed, earlier):
                results.extend(settle_reported(project, branch, find_owner, act=args.act))
                continue
            if (issue := closed_issue(project, branch)) is None:
                continue
            with advisor_lock(args.repo, issue):
                results.extend(clean_branch(project, issue, branch, find_owner, act=args.act))
        except ERRORS as error:
            results.append((f"keep branch {branch}: {error}", True))
    return results


def settle_reported(project, branch, find_owner, *, act):
    """Forget a missing remote beside a branch or worktree an earlier pass keeps."""
    rows = [row for row in ledger(project) if owned_branch(row) == branch]
    issues = {row.issue for row in rows if row.kind == "remote_branch"}
    if not issues or all(row.kind == "remote_branch" for row in rows) or remote_head(project.root, branch):
        return []
    if closed_issue(project, branch) is None:
        return []
    results = []
    for issue in sorted(issues):
        with advisor_lock(project.repository, issue):
            if not (claim(project, find_owner, issue, branch) or closed_unleased(project, issue)[1]):
                results.extend(forget_absent(project, issue, branch, branch_heads(project.root, branch), act=act,
                                             kinds={"remote_branch"}))
    return results


def clean_branch(project, issue, branch, find_owner, *, act):
    def keep(reason):
        return [(f"keep branch {branch} of #{issue}: {reason}", False)]

    reason = claim(project, find_owner, issue, branch)
    if not reason:
        ticket, reason = closed_unleased(project, issue)
    if reason:
        return keep(reason)
    root, recorded = project.root, any(owned_branch(row) == branch for row in ledger(project))
    heads = branch_heads(root, branch)
    settled = forget_absent(project, issue, branch, heads, act=act)
    if not heads:
        return settled
    if reason := branch_block(project, ticket, issue, branch, recorded):
        return settled + keep(reason)
    base = base_head(root, project.base_branch)
    total, unique = unique_commits(root, base, heads)
    count = f"({total} unique commit{'s' if total != 1 else ''})"
    if not act:
        if not unique:
            return [*settled, (f"would delete {branch} of #{issue} {count}", False)]
        path = bundle_path(root, base, issue, unique)[0].relative_to(root)
        return [*settled, (f"would bundle {branch} of #{issue} to {path} and delete it {count}", False)]
    path = save_bundle(root, base, issue, branch, unique).relative_to(root) if unique else None
    reason = claim(project, find_owner, issue, branch)
    if not reason:
        ticket, reason = closed_unleased(project, issue)
    if reason := reason or branch_block(project, ticket, issue, branch, recorded):
        return settled + keep(reason)
    if not descends(root, base_head(root, project.base_branch), base):
        raise GitHubError(f"origin/{project.base_branch} was rewound during cleanup")
    delete_branch(root, branch, heads)
    left = branch_heads(root, branch)
    forget_absent(project, issue, branch, left, act=True)
    if left:
        places = " and ".join("on GitHub" if ref.startswith(REMOTE) else "in the main checkout" for ref in left)
        return [*settled, (f"keep branch {branch} of #{issue}: it appeared {places} during cleanup", True)]
    done = f"bundled {branch} of #{issue} to {path} and deleted it" if path else f"deleted {branch} of #{issue}"
    return [*settled, (f"{done} {count}", False)]


def closed_unleased(project, issue):
    ticket = cleanup.decision_issue(cleanup.track, project.repository, issue)
    if ticket.get("state") != "closed" or ticket.get("leases") != [] or cleanup.leased(project, issue):
        return ticket, f"#{issue} is open or has a live lease"
    return ticket, None


def claim(project, find_owner, issue, branch):
    owner = find_owner(issue, {branch}, project if project.database.is_file() else None, set())
    if owner is None:
        return None
    return f"#{owner} {'' if owner == issue else 'claims it and '}is open or has a live lease"


def branch_block(project, ticket, issue, branch, recorded):
    pulls = cleanup.sample("pulls", project.repository)
    if (branch in open_branches(pulls)
            or any((pull.get("state") or "").lower() == "open" for pull in linked_pulls(ticket))):
        return "it has an open pull request"
    if branch in merged_branches(pulls):
        return "it has a merged pull request"
    if any(merged(pull) for pull in linked_pulls(ticket)):
        return f"#{issue} has a merged pull request"
    if not recorded and cleanup.declared_branches(ticket) - {branch}:
        return f"#{issue} names another branch"
    rows = [row for row in ledger(project) if owned_branch(row) == branch]
    if path := checkout_path(project, branch, rows):
        return f"it is checked out at {path}"
    hosts = sorted({row.host for row in rows if row.kind != "remote_branch" and row.host != project.host})
    return f"host {hosts[0]} records it" if hosts else None


def merged_branches(pulls):
    return {(pull.get("head") or {}).get("ref") for pull in pulls.values() if merged(pull)}


def open_branches(pulls):
    return {(pull.get("head") or {}).get("ref") for pull in pulls.values()
            if not merged(pull) and (pull.get("state") or "").lower() != "closed"}


def linked_pulls(ticket):
    return [pull for pull in (ticket.get("pull_request"), *(ticket.get("pull_requests") or ())) if pull]


def ledger(project):
    if not project.database.is_file():
        return []
    with open_project(project.database) as store:
        return store.owned()


def absent(project, row, branch, heads):
    if row.kind == "remote_branch":
        return REMOTE + branch not in heads
    if row.host != project.host:
        return False
    return not present(row.identity) if row.kind == "worktree" else LOCAL + branch not in heads


def forget_absent(project, issue, branch, heads, *, act, kinds=frozenset(("remote_branch", "local_branch", "worktree"))):
    results = []
    for row in ledger(project):
        if row.issue != issue or row.kind not in kinds or owned_branch(row) != branch or not absent(project, row, branch, heads):
            continue
        if act:
            with open_project(project.database) as store:
                if not store.retire_owned(row):
                    continue
        results.append((f"{'forgot' if act else 'would forget'} {row.kind} {row.identity} of #{issue}: it is gone", False))
    return results


def present(path):
    try:
        return checkout_exists(None, path)
    except OSError:
        return True


def checkout_path(project, branch, rows):
    for path, name in checkouts(project.root):
        if name == branch:
            return path
    for tree in project.listing.get("worktrees") or []:
        if ((tree.get("branch") or "").removeprefix("refs/heads/") == branch and present(tree["path"])
                and (tree.get("projectId") or "").casefold() == f"github:{project.repository}".casefold()):
            return tree["path"]
    return next((row.identity for row in rows if row.kind == "worktree" and row.host == project.host
                 and present(row.identity)), None)


def mentions(message, text):
    return re.search(rf"(?<![\w./-]){re.escape(text)}(?![\w./-])", message)


def reported(project, branch, proposed, earlier):
    """Whether an earlier pass failed on this branch or already answered for its worktree."""
    if any(failed and mentions(message, branch) for message, failed in earlier):
        return True
    rows = [row for row in ledger(project) if owned_branch(row) == branch]
    path = checkout_path(project, branch, rows)
    if path is None:
        return False
    return (any(mentions(message, text) for message, _ in earlier for text in (branch, path))
            or not proposed and any(row.kind == "worktree" for row in rows))


def closed_issue(project, branch):
    issues = {row.issue for row in ledger(project) if owned_branch(row) == branch}
    if not issues:
        return cleanup.closed_ticket(project.repository, branch)
    if any(cleanup.decision_issue(cleanup.track, project.repository, issue).get("state") != "closed" for issue in issues):
        return None
    return max(issues)
