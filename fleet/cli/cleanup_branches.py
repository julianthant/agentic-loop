"""The last `fleet cleanup` pass: branches left by tickets closed without a merge."""

import re
from pathlib import Path
from types import SimpleNamespace

from fleet.cli import cleanup
from fleet.cli.track import TrackingError
from fleet.finish import merged
from fleet.finish.branches import (
    branch_heads, bundle_path, checkouts, delete_branch, local_branches, save_bundle, unique_commits,
)
from fleet.finish.owned import checkout_exists, owned_branch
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
    landed = {(pull.get("head") or {}).get("ref") for pull in pulls.values() if merged(pull)}
    proposed = open_branches(pulls)
    find_owner, results = cleanup.owner_finder(args), []
    for branch in sorted(names):
        if (not branch.startswith("task/") or branch in project.protected or branch in landed
                or args.branch not in (None, branch)):
            continue
        try:
            if reported(project, branch, branch in proposed, earlier):
                continue
            if (issue := closed_issue(project, branch)) is None:
                continue
            with advisor_lock(args.repo, issue):
                results.extend(clean_branch(project, issue, branch, find_owner, act=args.act))
        except ERRORS as error:
            results.append((f"keep branch {branch}: {error}", True))
    return results


def clean_branch(project, issue, branch, find_owner, *, act):
    def keep(reason):
        return [(f"keep branch {branch} of #{issue}: {reason}", False)]

    ticket, reason = branch_block(project, issue, branch)
    if reason:
        return keep(reason)
    root, heads = project.root, branch_heads(project.root, branch)
    if not heads:
        return forget_rows(project, issue, branch, act=act)
    if any(merged(pull) for pull in linked_pulls(ticket)):
        return keep(f"#{issue} has a merged pull request")
    ledgered = project if project.database.is_file() else None
    if (owner := find_owner(issue, {branch}, ledgered, set())) is not None:
        return keep(f"#{owner} claims it and is open or has a live lease")
    total, unique = unique_commits(root, project.base_branch, heads)
    count = f"({total} unique commit{'s' if total != 1 else ''})"
    if not act:
        if not unique:
            return [(f"would delete {branch} of #{issue} {count}", False)]
        path = bundle_path(root, issue, unique)[0].relative_to(root)
        return [(f"would bundle {branch} of #{issue} to {path} and delete it {count}", False)]
    path = save_bundle(root, project.base_branch, issue, branch, unique).relative_to(root) if unique else None
    _, reason = branch_block(project, issue, branch)
    if reason:
        return keep(reason)
    delete_branch(root, branch, heads)
    forget_rows(project, issue, branch, act=True)
    done = f"bundled {branch} of #{issue} to {path} and deleted it" if path else f"deleted {branch} of #{issue}"
    return [(f"{done} {count}", False)]


def branch_block(project, issue, branch):
    ticket = cleanup.decision_issue(cleanup.track, project.repository, issue)
    if ticket.get("state") != "closed" or ticket.get("leases") != [] or cleanup.leased(project, issue):
        return ticket, f"#{issue} is open or has a live lease"
    if (branch in open_branches(cleanup.sample("pulls", project.repository))
            or any((pull.get("state") or "").lower() == "open" for pull in linked_pulls(ticket))):
        return ticket, "it has an open pull request"
    rows = [row for row in ledger(project) if owned_branch(row) == branch]
    if not rows and cleanup.declared_branches(ticket) - {branch}:
        return ticket, f"#{issue} names another branch"
    if path := checkout_path(project, branch, rows):
        return ticket, f"it is checked out at {path}"
    hosts = sorted({row.host for row in rows if row.kind != "remote_branch" and row.host != project.host})
    return ticket, f"host {hosts[0]} records it" if hosts else None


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


def forget_rows(project, issue, branch, *, act):
    results = []
    for row in ledger(project):
        if row.issue != issue or owned_branch(row) != branch:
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
