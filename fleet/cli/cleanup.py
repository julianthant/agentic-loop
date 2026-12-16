import os
import re
import sys
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from fleet.cli import track
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import WSL_HOST, load_machine, orca_target
from fleet.config.project import ConfigError, load_project
from fleet.finish import merged
from fleet.finish.branches import base_head, descends
from fleet.finish.cleanup import (
    clean_worktrees, task_worktree, unlanded_work, worktree_leftovers, worktree_listing,
)
from fleet.finish.owned import clean_abandoned, clean_owned, ledger_owners, owned_branch
from fleet.github.client import GitHubError
from fleet.github.tickets import branch_name
from fleet.loop.issue import decision_issue
from fleet.loop.run.advisor import advisor_lock
from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import TERMINAL_GONE
from fleet.store import StoreError, open_project

WAIT_SECONDS, POLL_SECONDS = 3600, 10
LIST_WAIT_SECONDS, LIST_POLL_SECONDS = 60, 1
BRANCH_LINE = re.compile(r"^[ \t]*branch:[ \t]*(\S.*)$", re.MULTILINE | re.IGNORECASE)
sleep, clock = time.sleep, time.monotonic


def add_parser(verbs):
    parser = verbs.add_parser("cleanup", help="list, or with --act remove, worktrees and branches left by finished tickets")
    session_arguments(parser, ("repo",))
    parser.add_argument("--project", type=Path, default=Path(os.getenv("FLEET_PROJECT") or Path.cwd()))
    parser.add_argument("--branch", help="only the worktree on this branch")
    parser.add_argument("--act", action="store_true", help="remove what is listed (default: list only)")
    parser.add_argument("--after", metavar="TERMINAL", help="first wait until Orca has released this terminal")
    parser.set_defaults(run_cleanup=run)


def run(args):
    orca = Orca(timeout=60)
    try:
        if args.after and not released(orca, args.after):
            return fail(f"terminal {args.after} still open after {WAIT_SECONDS // 60} min; "
                        f"run `fleet cleanup --repo {args.repo} --act` later")
        pulls, heads = sample("pulls", args.repo), sample("heads", args.repo)
        results, ledger_branches = finish_ledger(args, orca, pulls, heads)
        legacy = [pull for pull in pulls.values() if (pull.get("head") or {}).get("ref") not in ledger_branches]
        listing = worktree_listing(orca)
        found = worktree_leftovers(orca, args.repo, legacy, heads, args.branch, listing)
        project = closed_project(args)
    except (ConfigError, OrcaError, StoreError, TrackingError) as error:
        return fail(str(error))
    results.extend(clean_worktrees(orca, found, act=args.act))
    if project is not None:
        from fleet.cli.cleanup_branches import clean_branches

        results.extend(clean_closed(args, project, orca, listing))
        results.extend(clean_branches(args, project, listing, pulls, heads, tuple(results)))
    for message, _ in results:
        print(message)
    return int(any(failed for _, failed in results))


def closed_project(args):
    root = args.project.resolve()
    if not (root / "fleet.toml").is_file():
        return None
    config = load_project(root)
    if config["repository"].casefold() != args.repo.casefold():
        return None
    return SimpleNamespace(repository=args.repo, root=root, database=root / "roadmap" / "project.sqlite3",
                           base_branch=config["base_branch"],
                           protected=protected_branches(config))


def protected_branches(config):
    return {"main", "staging", *(config[name] for name in ("base_branch", "staging_branch", "production_branch"))}


def clean_closed(args, project, orca, listing):
    results, find_owner = [], owner_finder(args)
    for worktree in listing.get("worktrees") or []:
        path, branch = worktree["path"], task_worktree(worktree, args.repo, project.base_branch)
        if branch is None or branch in project.protected or args.branch not in (None, branch):
            continue
        try:
            if claimed(project, path, branch) or (issue := closed_ticket(args.repo, branch)) is None:
                continue
            with advisor_lock(args.repo, issue):
                project.base_commit = base_head(project.root, project.base_branch)
                if reason := removal_block(project, orca, issue, path, branch, find_owner):
                    results.append((f"keep {path}: {reason}", True))
                else:
                    row = {"path": path, "branch": branch, "proven": True}
                    results.extend(clean_worktrees(orca, [row], act=args.act))
        except (GitHubError, OrcaError, StoreError, TrackingError, OSError) as error:
            results.append((f"keep {path}: {error}", True))
    return results


def removal_block(project, orca, issue, path, branch, find_owner):
    if reason := current_block(project, orca, issue, path, branch):
        return reason
    if (owner := find_owner(issue, {branch})) is not None:
        return f"#{owner} names {branch} and is open or has a live lease"
    if reason := current_block(project, orca, issue, path, branch):
        return reason
    return f"#{issue} has a live lease" if leased(project, issue) else claimed(project, path, branch)


def current_block(project, orca, issue, path, branch):
    ticket = decision_issue(track, project.repository, issue)
    if ticket.get("state") != "closed" or ticket.get("leases") != [] or leased(project, issue):
        return f"#{issue} is open or has a live lease"
    if declared_branches(ticket) - {branch}:
        return f"#{issue} names another branch"
    if reason := claimed(project, path, branch):
        return reason
    current = orca.call("worktree", "show", "--worktree", f"path:{path}").get("worktree") or {}
    if task_worktree(current, project.repository, project.base_branch) != branch:
        return f"Orca no longer lists it as the {branch} worktree"
    if reason := rewound(project):
        return reason
    return unlanded_work(path, branch, project.base_branch, project.base_commit)


def rewound(project):
    previous, project.base_commit = project.base_commit, base_head(project.root, project.base_branch)
    if not descends(project.root, project.base_commit, previous):
        return f"origin/{project.base_branch} was rewound during cleanup"
    return None


def declared_branches(ticket):
    return {branch_name(value) for value in BRANCH_LINE.findall(ticket.get("body") or "")}


def owner_finder(args):
    return partial(other_owner, args.repo, None if args.act else clock())


def other_owner(repo, since, issue, branches, project=None, verified=None):
    rows = {row["number"]: row for row in issues_since(repo, clock() if since is None else since)}
    leases = api("leases", repo=repo)
    if not isinstance(leases, list) or not all(isinstance(lease, dict) and lease.get("issue") for lease in leases):
        raise TrackingError("tracking returned invalid leases")
    live = {lease["issue"] for lease in leases}
    owners = set()
    if project is not None:
        owners, stored, _ = ledger_owners(project, issue, branches)
        live |= stored
    for number in sorted((live | owners) - rows.keys()):
        rows[number] = decision_issue(track, repo, number)
    for number, row in rows.items():
        if row.get("state") == "closed" and not row.get("leases") and number not in live:
            continue
        if number == issue or number in owners or declared_branches(row) & branches:
            return number
    if verified is not None:
        verified |= owners
    return None


def issues_since(repo, since):
    deadline = clock() + LIST_WAIT_SECONDS
    while True:
        asked, reply = clock(), api("issues", repo=repo)
        if (isinstance(reply, dict) and not reply.get("stale") and not reply.get("error")
                and isinstance(reply.get("data"), list)):
            age, duration = reply.get("age_seconds"), reply.get("duration_seconds")
            if age is not None and duration is not None and asked - age - duration >= since:
                return reply["data"]
        if clock() >= deadline:
            raise TrackingError("tracking has no issue list read since this check")
        sleep(LIST_POLL_SECONDS)


def leased(project, issue):
    if not project.database.is_file():
        return False
    with open_project(project.database) as store:
        return any(lease.issue == issue for lease in store.list_leases())


def claimed(project, path, branch):
    if branch in branches_in_use(sample("pulls", project.repository)):
        return f"{branch} has an open or merged pull request"
    if not project.database.is_file():
        return None
    with open_project(project.database) as store:
        for row in store.owned():
            if row.kind == "worktree" and row.identity == path or owned_branch(row) == branch:
                return f"the project ledger records it for #{row.issue}"
    return None


def branches_in_use(pulls):
    return {(pull.get("head") or {}).get("ref") for pull in pulls.values()
            if merged(pull) or (pull.get("state") or "").lower() != "closed"}


def closed_ticket(repo, branch):
    _, *name = branch.split("/")
    if len(name) == 1 and name[0].isdigit():
        tickets = [api("issue-lookup", repo=repo, number=name[0])]
    elif len(name) == 2:
        tickets = api("issue-lookup", repo=repo, prefix=f"{name[0]} / {name[1]}:")
    else:
        return None
    if not isinstance(tickets, list) or not all(isinstance(ticket, dict) for ticket in tickets):
        raise TrackingError(f"tracking returned invalid issue matches for {branch}")
    if len(tickets) != 1 or tickets[0].get("state") != "closed":
        return None
    return tickets[0]["number"]


def released(orca, terminal):
    deadline = clock() + WAIT_SECONDS
    while clock() < deadline:
        try:
            if orca.call("terminal", "show", "--terminal", terminal).get("terminal", {}).get("connected") is False:
                return True
        except OrcaError as error:
            if error.code in TERMINAL_GONE:
                return True
        sleep(POLL_SECONDS)
    return False


def finish_ledger(args, orca, pulls, heads):
    root = args.project.resolve()
    database = root / "roadmap" / "project.sqlite3"
    if not database.is_file():
        return [], set()
    config = load_project(root)
    if config["repository"].casefold() != args.repo.casefold():
        return [], set()
    hosts = {host: entry["checkout"] for host, entry in config["hosts"].items() if host != WSL_HOST}
    project = SimpleNamespace(repository=args.repo, root=root, database=database, base_branch=config["base_branch"],
                              hosts=hosts, protected=protected_branches(config))
    with open_project(database) as store:
        ledger = store.owned()
    if not ledger:
        return [], set()
    machine = load_machine()
    local = machine["accounts"].get("local_host", "local")
    orcas = {host: Orca(**orca_target(machine, host)) for host in hosts
             if host != local and host in machine["hosts"]}
    orcas[local] = orca
    results, branches = [], set()
    for pull in pulls.values():
        branch = (pull.get("head") or {}).get("ref")
        if not merged(pull) or args.branch not in (None, branch):
            continue
        number = str(pull["number"])
        issues = {row.issue for row in ledger if (row.kind == "pr" and row.identity == number)
                  or (row.kind == "worktree" and row.detail == branch)}
        for issue in sorted(issues):
            branches.add(branch)
            clean = partial(clean_owned, project, issue, pull, orcas, set(), act=args.act)
            results.extend(unleased(project, issue, clean))
    with open_project(database) as store:
        ledger = store.owned()
    results.extend(finish_abandoned(args, project, ledger, pulls, heads, orcas))
    return results, branches


def finish_abandoned(args, project, ledger, pulls, heads, orcas):
    owned = {(row.issue, row.detail if row.kind == "worktree" else row.identity)
             for row in ledger if row.kind in ("worktree", "local_branch", "remote_branch")}
    in_use = branches_in_use(pulls)
    results, states, find_owner = [], {}, owner_finder(args)
    for issue in sorted({issue for issue, _ in owned}):
        branches = {branch for number, branch in owned if number == issue}
        if branches & (in_use | project.protected) or args.branch is not None and args.branch not in branches:
            continue
        try:
            for number in sorted({number for number, branch in owned if branch in branches}):
                if number not in states:
                    states[number] = decision_issue(track, args.repo, number)
                if states[number].get("state") != "closed":
                    break
            else:
                rows = [row for row in ledger if row.issue == issue]
                project.base_commit = base_head(project.root, project.base_branch)
                clean = partial(clean_abandoned, project, rows, heads, orcas, set(), act=args.act,
                                guard=partial(shared_resources, project, find_owner, issue, branches))
                results.extend(unleased(project, issue, clean))
        except (GitHubError, TrackingError) as error:
            results.append((f"keep owned resources for #{issue}: {error}", True))
    return results


def shared_resources(project, find_owner, issue, branches, verified):
    if (owner := find_owner(issue, branches, project, verified)) is None:
        if branches & branches_in_use(sample("pulls", project.repository)):
            return [(f"keep owned resources for #{issue}: its branch has an open or merged pull request", True)]
        if reason := rewound(project):
            return [(f"keep branch {branch} of #{issue}: {reason}", True) for branch in sorted(branches)]
        return []
    return [(f"keep owned resources for #{issue}: #{owner} claims its branch or checkout and is open or has a live lease",
             True)]


def unleased(project, issue, clean):
    with advisor_lock(project.repository, issue), open_project(project.database) as store:
        if any(lease.issue == issue for lease in store.list_leases()):
            return [(f"keep owned resources for #{issue}: wait for its lease to end", True)]
        return clean()


def leftovers(orca, repo, branch=None):
    pulls, heads = sample("pulls", repo), sample("heads", repo)
    return worktree_leftovers(orca, repo, pulls.values(), heads, branch)


def sample(route, repo, **query):
    reply = api(route, repo=repo, **query)
    if reply.get("stale") or not isinstance(reply.get("data"), dict):
        raise TrackingError(f"{route} are not available from tracking yet")
    return reply["data"]


def fail(message):
    print(f"fleet cleanup: {message}", file=sys.stderr)
    return 1
