import sys
from pathlib import Path

from fleet.config.project import load_project
from fleet.github.checkout import git
from fleet.github.scope import path_problem
from fleet.github.tickets import owned_pathspecs


def net_change_problem(project, worktree, sha):
    base = load_project(Path(project))["base_branch"]
    fetch_base(worktree, base)
    if not changed(worktree, base, sha, []):
        return f"{sha} has no change against origin/{base}: push the ticket's work before handing it back"
    return None


def fetch_base(worktree, base):
    code, output = git(worktree, "fetch", "--quiet", "origin", base)
    if code:
        raise OSError(f"could not fetch origin/{base}: {output}")


def scope_problem(project, ticket, worktree, args, issue):
    owned = owned_pathspecs(issue.get("body"))
    config = load_project(Path(project))
    tickets = config.get("tickets", {})
    listed = tickets.get("name_in_pr_body", [])
    if owned is None:
        print("fleet done: the ticket's Owned paths line is not a pathspec list, so paths outside it were not checked",
              file=sys.stderr, flush=True)
        if not listed:
            return None
    base = config["base_branch"]
    fetch_base(worktree, base)
    body = ticket / "pr-body.md"
    named = body.read_text(encoding="utf-8") if body.is_file() else ""
    return path_problem(owned, tickets, named, lambda specs: changed(worktree, base, args.pushed, specs))


def changed(worktree, base, sha, pathspecs):
    code, output = git(worktree, "diff", "--name-only", "--no-renames", "-z", f"origin/{base}...{sha}", "--", *pathspecs)
    if code:
        raise OSError(f"could not list the paths {sha} changes: {output}")
    return output.split("\0")[:-1] if "\0" in output else []
