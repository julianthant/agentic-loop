import re

from fleet.github.checkout import git
from fleet.loop.escalation import trusted

EVIDENCE = re.compile(r"\(evidence:\s*([a-z0-9][a-z0-9-]*)\)")
POSTED = re.compile(r"Evidence:\s*([a-z0-9][a-z0-9-]*)")
COMMIT = re.compile(r"\b[0-9a-f]{10,40}\b")


def evidence_names(issue):
    names = EVIDENCE.findall(issue.get("body") or "")
    for row in trusted(issue.get("comments") or []):
        if row["body"].lstrip().startswith("Ruling:"):
            names += EVIDENCE.findall(row["body"])
    return list(dict.fromkeys(names))


def evidence_problem(worktree, issue, sha):
    names = evidence_names(issue)
    if not names:
        return None
    tree = tree_of(worktree, sha)
    if tree is None:
        raise OSError(f"could not read the tree of {sha}")
    posted = set()
    for row in trusted(issue.get("comments") or []):
        match = POSTED.match(row["body"].lstrip().lstrip("#").lstrip())
        if match and match[1] in names and any(
                sha.startswith(token) or tree_of(worktree, token) == tree for token in COMMIT.findall(row["body"])):
            posted.add(match[1])
    missing = [name for name in names if name not in posted]
    if missing:
        return (f"no evidence posted for {', '.join(missing)}: post one issue comment each, starting "
                f"'Evidence: <name>' and naming {sha} or a commit with the same tree")
    return None


def tree_of(worktree, commit):
    code, output = git(worktree, "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}")
    return None if code else output
