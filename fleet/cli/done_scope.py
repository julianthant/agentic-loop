import sys
from pathlib import Path

from fleet.config.project import load_project
from fleet.github.checkout import git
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
    problems = []
    if owned is not None:
        allowed = owned + tickets.get("always_allowed", [])
        outside = unnamed(named, changed(worktree, base, args.pushed, [".", *(f":(exclude,glob){spec}" for spec in allowed)]))
        if outside:
            problems.append(f"changed paths outside the ticket's Owned paths: {', '.join(outside)}. "
                            "Revert each, or name it in pr-body.md with the reason it had to change")
    if listed and (missing := unnamed(named, changed(worktree, base, args.pushed, [f":(glob){spec}" for spec in listed]))):
        problems.append(f"pr-body.md must name each changed {', '.join(missing)}, with what changed in it")
    return "; ".join(problems) or None


def unnamed(named, paths):
    return [path for path in paths if path not in named]


def changed(worktree, base, sha, pathspecs):
    code, output = git(worktree, "diff", "--name-only", "--no-renames", "-z", f"origin/{base}...{sha}", "--", *pathspecs)
    if code:
        raise OSError(f"could not list the paths {sha} changes: {output}")
    return output.split("\0")[:-1] if "\0" in output else []
