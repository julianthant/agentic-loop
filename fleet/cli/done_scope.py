import re
import sys
from pathlib import Path

from fleet.cli.done_evidence import diagnosis_problem, history_problem
from fleet.config.project import load_project
from fleet.github.checkout import git
from fleet.github.scope import path_problem
from fleet.github.tickets import owned_pathspecs
from fleet.loop.run.followups import follow_up, linked_pulls
from fleet.loop.run.metadata import CLOSING, parse_body
from fleet.loop.run.ticket_groups import check_members


def net_change_problem(project, worktree, sha):
    base = load_project(Path(project))["base_branch"]
    fetch_base(worktree, base)
    if not changed(worktree, base, sha, []):
        return (f"{sha} has no change against origin/{base}: push the ticket's work before handing it back. "
                "A read-only investigation pushes nothing: send its findings with fleet ask --findings")
    return None


def fetch_base(worktree, base):
    code, output = git(worktree, "fetch", "--quiet", "origin", base)
    if code:
        raise OSError(f"could not fetch origin/{base}: {output}")


def commit_problem(worktree, base, head, plan):
    code, log = git(worktree, "log", "--no-merges", "--format=%B%x00", f"origin/{base}..{head}")
    if code:
        raise OSError("could not read ticket commit messages")
    allowed = {str(number) for number in plan["issues"]}
    for message in log.split("\0"):
        if not message.strip():
            continue
        subject = message.strip().splitlines()[0]
        match = re.fullmatch(r"(?:feat|fix|refactor|test|chore)\([a-z0-9-]+\)!?: .+ \(#([0-9]+)\)", subject)
        if not match or match[1] not in allowed or CLOSING.search(message):
            return "Use scoped Conventional Commits ending in a child issue number. Leave closing keywords to the PR."
    return None


def scope_problem(project, ticket, worktree, args, issue):
    config = load_project(Path(project))
    tickets = config.get("tickets", {})
    decision = follow_up(args.repo, args.issue, issue.get("body"), issue.get("comments") or [], linked_pulls(issue),
                         config.get("operator_approval_paths", []))
    if decision is not None:
        return follow_up_problem(decision, tickets, config["base_branch"], ticket, worktree, args.pushed, issue)
    owned = owned_pathspecs(issue.get("body"))
    if plan := issue.get("assignment"):
        owned = check_members(issue["ticket_members"])
        if not parse_body(args.issue, pr_body(ticket), plan):
            return "Write pr-body.md with a Title: first line before handoff"
        if problem := commit_problem(worktree, config["base_branch"], args.pushed, plan):
            return problem
    listed = tickets.get("name_in_pr_body", [])
    if owned is None:
        print("fleet done: the ticket's Owned paths line is not a pathspec list, so paths outside it were not checked",
              file=sys.stderr, flush=True)
        if not listed:
            return None
    base = config["base_branch"]
    fetch_base(worktree, base)
    return path_problem(owned, tickets, pr_body(ticket), lambda specs: changed(worktree, base, args.pushed, specs))


def follow_up_problem(decision, tickets, base, ticket, worktree, sha, issue):
    if decision.reason:
        return (f"this ticket is a read-only investigation: {decision.reason}. Push nothing and send the findings "
                "with fleet ask --findings")
    fetch_base(worktree, base)
    problems = []
    if outside := changed(worktree, base, sha, [".", *(f":(exclude,glob){path}" for path in decision.paths)]):
        problems.append(f"changed paths outside the approved follow-up: {', '.join(outside)}. "
                        "Use fleet ask. Naming one in pr-body.md does not extend the grant")
    problems.append(path_problem(None, tickets, pr_body(ticket), lambda specs: changed(worktree, base, sha, specs)))
    problems.append(diagnosis_problem(worktree, issue, sha, f"origin/{base}", decision.paths))
    problems.append(history_problem(worktree, decision, sha, f"origin/{base}"))
    return "; ".join(problem for problem in problems if problem) or None


def pr_body(ticket):
    body = ticket / "pr-body.md"
    return body.read_text(encoding="utf-8") if body.is_file() else ""


def changed(worktree, base, sha, pathspecs):
    code, output = git(worktree, "diff", "--name-only", "--no-renames", "-z", f"origin/{base}...{sha}", "--", *pathspecs)
    if code:
        raise OSError(f"could not list the paths {sha} changes: {output}")
    return output.split("\0")[:-1] if "\0" in output else []
