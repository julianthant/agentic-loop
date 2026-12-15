"""Build a local landing branch without moving any input ref."""

from dataclasses import dataclass
from tempfile import TemporaryDirectory

from fleet.github.checkout import PINNED, git
from fleet.github.client import GitHubError
from fleet.store.authors import COMMIT


@dataclass(frozen=True)
class Batch:
    head: str | None
    branch: str | None
    included: tuple[str, ...]
    conflicts: tuple


def _checked(root, *args, env=None):
    code, output = git(root, *PINNED, *args, extra_env=env)
    if code:
        raise GitHubError(f"git {args[0]} failed: {output}")
    return output


def build_batch(root, base, members):
    """Use full local commit IDs, in order. Only the final branch survives."""
    objects = _checked(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with TemporaryDirectory() as checkout:
        _checked(checkout, "init", "--quiet")
        env = {"GIT_OBJECT_DIRECTORY": objects}

        def run(*args):
            return _checked(checkout, *args, env=env)

        run("checkout", "--detach", base)
        current = base
        included = []
        for member in members:
            tree = run("merge-tree", "--write-tree", current, member)
            # Pin both timestamps so retries yield the same commit even across processes.
            date = run("show", "-s", "--format=%cI", member)
            env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
            head = run("-c", "user.name=Fleet", "-c", "user.email=fleet@localhost",
                       "commit-tree", tree, "-p", current, "-p", member, "-m", f"Merge {member}")
            if not COMMIT.fullmatch(head) or run("show", "-s", "--format=%T %P", head) != f"{tree} {current} {member}":
                raise GitHubError("batch merge does not match the previewed tree or parents")
            run("checkout", "--detach", head)
            if run("write-tree") != tree or run("status", "--porcelain"):
                raise GitHubError("batch checkout does not match the merged tree")
            included.append(member)
            current = head
    if not included:
        return Batch(None, None, (), ())
    branch = f"landing/{current}"
    ref = f"refs/heads/{branch}"
    if _checked(root, "for-each-ref", "--format=%(objectname)", ref) != current:
        _checked(root, "update-ref", "--no-deref", ref, current, "0" * 40)
    return Batch(current, branch, tuple(included), ())
