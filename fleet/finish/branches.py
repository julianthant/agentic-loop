"""Reads, bundles and deletes the branch of a ticket closed without a merge."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

from fleet.finish import linked
from fleet.finish.owned import cleanup_git
from fleet.finish.remote_branch import delete_remote, remote_head
from fleet.github.checkout import GitTimeout, ensure_commit
from fleet.github.client import GitHubError

LOCAL, REMOTE = "refs/heads/", "refs/remotes/origin/"
RECEIVE = ("git -c receive.denyDeletes=false -c receive.denyDeleteCurrent=refuse -c receive.denyCurrentBranch=refuse "
           "-c receive.autogc=false -c core.hooksPath=/dev/null receive-pack")


def checked_git(root, failure, *args):
    code, output = cleanup_git(root, *args)
    if code:
        raise GitHubError(f"{failure}: {output}")
    return output


def checkouts(root):
    rows = []
    for line in checked_git(root, "cannot list worktrees", "worktree", "list", "--porcelain").splitlines():
        field, _, value = line.partition(" ")
        if field == "worktree":
            rows.append([value, None])
        elif field == "branch":
            rows[-1][1] = value.removeprefix(LOCAL)
    return rows


def local_branches(root, pattern="task/"):
    output = checked_git(root, "cannot read local branches", "for-each-ref", "--format=%(objectname) %(refname)",
                         f"{LOCAL}{pattern}")
    return {ref.removeprefix(LOCAL): sha for sha, ref in (line.split() for line in output.splitlines())}


def branch_heads(root, branch):
    heads = {LOCAL + branch: local_branches(root, branch).get(branch), REMOTE + branch: remote_head(root, branch)}
    return {ref: sha for ref, sha in heads.items() if sha}


def fetch_commit(root, sha):
    try:
        if not ensure_commit(root, sha):
            raise GitHubError(f"cannot fetch {sha[:10]} for the unique commit count")
    except GitTimeout as error:
        raise GitHubError(f"fetching {sha[:10]} timed out") from error


def base_head(root, base):
    """The base commit on origin now; a tracking ref can still hold commits a rewind removed."""
    sha = remote_head(root, base)
    if sha is None:
        raise GitHubError(f"cannot confirm origin/{base}")
    fetch_commit(root, sha)
    return sha


def unique_commits(root, base, heads):
    def count(*shas):
        return int(checked_git(root, "cannot count commits outside the base", "rev-list", "--count", *shas,
                               f"^{base}", "--"))

    for sha in heads.values():
        fetch_commit(root, sha)
    return count(*heads.values()), {ref: sha for ref, sha in heads.items() if count(sha)}


def prerequisites(path):
    with path.open("rb") as bundle:
        for line in bundle:
            if not line.strip():
                return
            if line.startswith(b"-"):
                yield line[1:].split()[0].decode()


def descends(root, base, commit):
    return not cleanup_git(root, "merge-base", "--is-ancestor", commit, base)[0]


def restore(root, path, base, heads):
    """Unpack in a repository whose only ref is the base: `git bundle verify` never reads the pack."""
    objects = checked_git(root, "cannot find the object store", "rev-parse", "--path-format=absolute",
                          "--git-path", "objects")
    needed = checked_git(root, "cannot list the branch objects", "rev-list", "--objects", "--no-object-names",
                         *heads.values(), f"^{base}", "--").splitlines()
    with TemporaryDirectory() as folder:
        failure = "the bundle does not restore"
        checked_git(folder, failure, "init", "--quiet", "--bare")
        (Path(folder) / "objects" / "info" / "alternates").write_text(f"{objects}\n", encoding="utf-8")
        checked_git(folder, failure, "update-ref", f"{LOCAL}base", base)
        checked_git(folder, failure, "bundle", "unbundle", str(path))
        packed = set()
        for index in (Path(folder) / "objects" / "pack").glob("*.idx"):
            listing = checked_git(folder, failure, "verify-pack", "-v", str(index))
            packed |= {line.split(" ", 1)[0] for line in listing.splitlines()}
    if not packed.issuperset(needed):
        raise GitHubError("the bundle lacks commits or files that are not on the current base")


def verify_bundle(root, path, base, heads):
    checked_git(root, "the bundle does not verify", "bundle", "verify", str(path))
    listed = checked_git(root, "cannot list the bundle heads", "bundle", "list-heads", str(path)).splitlines()
    for ref, sha in heads.items():
        if f"{sha} {ref}" not in listed:
            raise GitHubError(f"the bundle does not list {sha[:10]} as {ref}")
    if not all(descends(root, base, commit) for commit in prerequisites(path)):
        raise GitHubError("the bundle needs commits that are not on the current base")
    restore(root, path, base, heads)


def bundle_path(root, base, issue, heads):
    """The first free bundle name, or the bundle that restores these heads from the base."""
    folder, number = Path(root) / "roadmap" / "tickets" / str(issue), 1
    if linked(root, folder):
        raise OSError(f"refusing to use {folder}: a link redirects it")
    while True:
        path = folder / ("branch.bundle" if number == 1 else f"branch-{number}.bundle")
        if not os.path.lexists(path):
            return path, False
        try:
            verify_bundle(root, path, base, heads)
            return path, True
        except GitHubError:
            number += 1


def save_bundle(root, base, issue, branch, heads):
    path, saved = bundle_path(root, base, issue, heads)
    if saved:
        return path
    if REMOTE + branch in heads:
        checked_git(root, "cannot fetch the remote branch", "fetch", "--no-write-fetch-head", "--no-tags", "--refmap=",
                    "origin", f"+{LOCAL}{branch}:{REMOTE}{branch}")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.partial")
    try:
        checked_git(root, "cannot write the bundle", "bundle", "create", str(partial), *heads, f"^{base}")
        verify_bundle(root, partial, base, heads)
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    return path


def delete_branch(root, branch, heads):
    local, ref = heads.get(LOCAL + branch), LOCAL + branch
    if branch_heads(root, branch) != heads:
        raise GitHubError("the branch moved during cleanup")
    if sha := heads.get(REMOTE + branch):
        delete_remote(root, branch, branch, sha)
    if local:
        checked_git(root, "local branch cleanup failed", "push", "--recurse-submodules=no", f"--receive-pack={RECEIVE}",
                    f"--force-with-lease={ref}:{local}", str(root), f":{ref}")
