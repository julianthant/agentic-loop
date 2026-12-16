from fleet.finish.owned import cleanup_git
from fleet.github.client import GitHubError


def delete_remote(root, branch, merged_branch, sha):
    ref = f"refs/heads/{branch}"
    code, output = cleanup_git(root, "ls-remote", "--refs", "origin", ref, authenticated=True)
    if code:
        raise GitHubError(f"remote branch proof failed: {output}")
    if not output:
        return
    if branch != merged_branch:
        raise GitHubError("the owned branch does not match the merged pull")
    if output.split() != [sha, ref]:
        raise GitHubError("remote branch moved after merge")
    code, output = cleanup_git(root, "push", "--recurse-submodules=no", f"--force-with-lease={ref}:{sha}",
                               "origin", f":{ref}", authenticated=True)
    if code:
        raise GitHubError(f"remote branch cleanup failed: {output}")
