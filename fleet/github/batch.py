"""Build a local landing branch without moving any input ref."""

from dataclasses import dataclass
from tempfile import TemporaryDirectory

from fleet.github.checkout import PINNED, _credentials, ensure_commit, git
from fleet.github.client import GitHubError
from fleet.store.authors import COMMIT


@dataclass(frozen=True)
class Conflict:
    head: str
    against: str
    paths: tuple[str, ...]
    earlier: tuple[tuple[str, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Batch:
    head: str | None
    branch: str | None
    included: tuple[str, ...]
    conflicts: tuple[Conflict, ...]


def _checked(root, *args, env=None):
    code, output = git(root, *PINNED, *args, git_env=env or {})
    if code:
        raise GitHubError(f"git {args[0]} failed: {output}")
    return output


def _preview(checkout, env, left, right):
    code, output = git(checkout, *PINNED, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                       "-z", left, right, git_env=env)
    tree, *paths = output.removesuffix("\0").split("\0")
    if COMMIT.fullmatch(tree) and output.endswith("\0"):
        if code == 0 and not paths:
            return tree, False, ()
        if code == 1 and all(paths):
            return tree, True, tuple(dict.fromkeys(paths))
    raise GitHubError("could not preview the batch merge")


def contributors(heads, conflict):
    found, seen, known = {}, set(), {}

    def check(group):
        if group not in known:
            known[group] = conflict(group)
        return known[group]

    pending = [tuple(heads)]
    while pending:
        group = pending.pop()
        if group in seen or found.keys() >= set(group) or check(group) is None:
            continue
        seen.add(group)
        if check(group) is False:
            pending.extend(tuple(other for other in group if other != head) for head in group)
            continue
        smallest = group
        for head in group:
            rest = tuple(other for other in smallest if other != head)
            if isinstance(check(rest), tuple):
                smallest = rest
        for head in smallest:
            found[head] = tuple(dict.fromkeys((*found.get(head, ()), *check(smallest))))
            pending.append(tuple(other for other in group if other != head))
    return {head: found[head] for head in heads if head in found}


def _earlier(checkout, env, base, included, member):
    def conflict(heads):
        current = base
        for head in heads:
            tree, conflicted, _ = _preview(checkout, env, current, head)
            if conflicted:
                return False
            current = _checked(checkout, "-c", "user.name=Fleet", "-c", "user.email=fleet@localhost",
                               "commit-tree", tree, "-p", current, "-p", head, "-m", f"Compare {head}", env=env)
        _, conflicted, paths = _preview(checkout, env, current, member)
        return paths if conflicted else None

    return tuple(contributors(included, conflict).items())


def build_batch(root, base, members):
    """Use full local commit IDs, in order. Only the final branch survives."""
    members = tuple(members)
    if not members:
        return Batch(None, None, (), ())
    objects = _checked(root, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with TemporaryDirectory() as checkout:
        _checked(checkout, "init", "--quiet")
        env = {"GIT_OBJECT_DIRECTORY": objects}

        def run(*args):
            return _checked(checkout, *args, env=env)

        for pin in (base, *members):
            if not isinstance(pin, str) or not COMMIT.fullmatch(pin) or run("cat-file", "-t", pin) != "commit":
                raise GitHubError("batch requires exact commit IDs")
        run("checkout", "--detach", base)
        current = base
        included = []
        conflicts = []
        for member in members:
            tree, conflicted, paths = _preview(checkout, env, base, member)
            if conflicted:
                conflicts.append(Conflict(member, "base", paths))
                continue
            if current != base:
                tree, conflicted, paths = _preview(checkout, env, current, member)
                if conflicted:
                    earlier = _earlier(checkout, env, base, included, member)
                    conflicts.append(Conflict(member, "member", paths, earlier))
                    continue
            date = run("show", "-s", "--format=%cI", member)
            env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
            head = run("-c", "user.name=Fleet", "-c", "user.email=fleet@localhost",
                       "commit-tree", tree, "-p", current, "-p", member, "-m", f"Merge {member}")
            if not COMMIT.fullmatch(head) or run("show", "-s", "--format=%T %P", head) != f"{tree} {current} {member}":
                raise GitHubError("batch merge does not match the previewed tree or parents")
            run("checkout", "--detach", head)
            if run("write-tree") != tree:
                raise GitHubError("batch checkout does not match the merged tree")
            included.append(member)
            current = head
    if not included:
        return Batch(None, None, (), tuple(conflicts))
    branch = f"landing/{current}"
    ref = f"refs/heads/{branch}"
    existing = _checked(root, "for-each-ref", "--format=%(refname) %(objectname)", ref)
    if existing != f"{ref} {current}":
        _checked(root, "update-ref", "--no-deref", ref, current, "0" * 40)
    if _checked(root, "rev-parse", "--verify", ref) != current:
        raise GitHubError("landing branch moved during the batch build")
    return Batch(current, branch, tuple(included), tuple(conflicts))


def _remote(root, *args):
    code, output = git(root, *_credentials(), *PINNED, *args)
    if code:
        raise GitHubError(f"git {args[0]} failed: {output}")
    return output


def remote_batch_head(root, branch):
    ref = f"refs/heads/{branch}"
    rows = (line.split() for line in _remote(root, "ls-remote", "origin", ref).splitlines())
    return next((row[0] for row in rows if len(row) == 2 and row[1] == ref and COMMIT.fullmatch(row[0])), None)


def publish_batch(root, branch, head):
    """Create the branch. The empty lease refuses a ref that already exists."""
    ref = f"refs/heads/{branch}"
    _remote(root, "push", "--recurse-submodules=no", f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")


def batch_tree(root, batch):
    head = batch["built_head"]
    tree = _checked(root, "rev-parse", f"{head}^{{tree}}")
    for member in reversed(batch["members"]):
        parents = _checked(root, "show", "-s", "--format=%P", head).split()
        if len(parents) != 2 or parents[1] != member["head"]:
            raise GitHubError("unexpected batch member")
        head = parents[0]
    if head != batch["base"]:
        raise GitHubError("unexpected batch base")
    return tree


def verified_merge(root, batch, sha, tip):
    if not all(ensure_commit(root, oid) for oid in (sha, tip)):
        return False
    expected = f"{batch['receipts']['tree']} {batch['base']} {batch['built_head']}"
    return (_checked(root, "show", "-s", "--format=%T %P", sha) == expected
            and contains_member(root, sha, tip))


def contains_member(root, head, sha):
    return git(root, *PINNED, "merge-base", "--is-ancestor", head, sha)[0] == 0


def proof_paths(root, base, head, extras):
    def changed(*specs):
        output = _checked(root, "diff", "--no-renames", "--no-ext-diff", "--ignore-submodules=none", "--name-only", "-z", base, head, "--", *specs)
        if output and not output.endswith("\0"):
            raise GitHubError("incomplete batch path list")
        return output.split("\0")[:-1]

    return changed(), {name: changed(*(f":(glob){spec}" for spec in specs)) for name, specs in extras.items()}
