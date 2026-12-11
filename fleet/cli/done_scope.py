import sys
from pathlib import Path

from fleet.cli.track import api
from fleet.config.project import load_project
from fleet.github.checkout import git
from fleet.github.tickets import owned_pathspecs


def outside_problem(project, ticket, worktree, args):
    owned = owned_pathspecs((api("issues", repo=args.repo, number=args.issue).get("data") or {}).get("body"))
    if owned is None:
        print("fleet done: the ticket's Owned paths line is not a pathspec list, so changed paths were not checked",
              file=sys.stderr, flush=True)
        return None
    config = load_project(Path(project))
    outside = changed_outside(worktree, config["base_branch"], args.pushed,
                              owned + config.get("tickets", {}).get("always_allowed", []))
    body = ticket / "pr-body.md"
    named = body.read_text(encoding="utf-8") if body.is_file() else ""
    unnamed = [path for path in outside if path not in named]
    if unnamed:
        return (f"changed paths outside the ticket's Owned paths: {', '.join(unnamed)}. "
                "Revert each, or name it in pr-body.md with the reason it had to change")
    return None


def changed_outside(worktree, base, sha, allowed):
    code, output = git(worktree, "fetch", "--quiet", "origin", base)
    if code:
        raise OSError(f"could not fetch origin/{base}: {output}")
    code, output = git(worktree, "diff", "--name-only", "--no-renames", "-z", f"origin/{base}...{sha}", "--", ".",
                       *(f":(exclude,glob){spec}" for spec in allowed))
    if code:
        raise OSError(f"could not list the paths {sha} changes: {output}")
    return output.split("\0")[:-1] if "\0" in output else []
