import os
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
from fleet.finish.cleanup import (
    clean_worktrees, unlanded_work, unmerged_worktrees, worktree_leftovers, worktree_listing,
)
from fleet.finish.owned import clean_abandoned, clean_owned, not_planned
from fleet.github.client import GitHubError
from fleet.loop.issue import decision_issue
from fleet.loop.run.advisor import advisor_lock
from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import TERMINAL_GONE
from fleet.store import StoreError, open_project

WAIT_SECONDS, POLL_SECONDS = 3600, 10
sleep, clock = time.sleep, time.monotonic


def add_parser(verbs):
    parser = verbs.add_parser("cleanup", help="list, or with --act remove, worktrees left by finished tickets")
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
        results, ledger_branches, owned = finish_ledger(args, orca, pulls, heads)
        legacy = [pull for pull in pulls.values() if (pull.get("head") or {}).get("ref") not in ledger_branches]
        listing = worktree_listing(orca)
        found = worktree_leftovers(orca, args.repo, legacy, heads, args.branch, listing)
        found += closed_worktrees(args, listing, pulls, owned)
    except (ConfigError, OrcaError, StoreError, TrackingError) as error:
        return fail(str(error))
    results.extend(clean_worktrees(orca, found, act=args.act))
    for message, _ in results:
        print(message)
    return int(any(failed for _, failed in results))


def closed_worktrees(args, listing, pulls, owned):
    root = args.project.resolve()
    if not (root / "fleet.toml").is_file():
        return []
    config = load_project(root)
    if config["repository"].casefold() != args.repo.casefold():
        return []
    base, rows = config["base_branch"], []
    for row in unmerged_worktrees(listing, args.repo, owned | branches_in_use(pulls), base, args.branch):
        try:
            if not ticket_closed(args.repo, row["branch"]):
                continue
            reason = unlanded_work(row["path"], row["branch"], base)
        except (GitHubError, TrackingError, OSError) as error:
            reason = str(error)
        rows.append(row | {"proven": reason is None, "keep": reason})
    return rows


def branches_in_use(pulls):
    return {(pull.get("head") or {}).get("ref") for pull in pulls.values()
            if merged(pull) or (pull.get("state") or "").lower() != "closed"}


def ticket_closed(repo, branch):
    _, *name = branch.split("/")
    if len(name) == 1 and name[0].isdigit():
        tickets = [api("issue-lookup", repo=repo, number=name[0])]
    elif len(name) == 2:
        tickets = api("issue-lookup", repo=repo, prefix=f"{name[0]} / {name[1]}:")
    else:
        return False
    if not isinstance(tickets, list) or not all(isinstance(ticket, dict) for ticket in tickets):
        raise TrackingError(f"tracking returned invalid issue matches for {branch}")
    if len(tickets) != 1 or tickets[0].get("state") != "closed":
        return False
    issue = decision_issue(track, repo, tickets[0]["number"])
    return issue.get("state") == "closed" and issue.get("leases") == []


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
        return [], set(), set()
    config = load_project(root)
    if config["repository"].casefold() != args.repo.casefold():
        return [], set(), set()
    hosts = {host: entry["checkout"] for host, entry in config["hosts"].items() if host != WSL_HOST}
    project = SimpleNamespace(repository=args.repo, root=root, database=database, base_branch=config["base_branch"],
                              hosts=hosts)
    with open_project(database) as store:
        ledger = store.owned()
    if not ledger:
        return [], set(), set()
    owned = {row.detail if row.kind == "worktree" else row.identity
             for row in ledger if row.kind in ("worktree", "local_branch")}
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
    results.extend(finish_abandoned(args, project, ledger, pulls, heads, orcas))
    return results, branches, owned


def finish_abandoned(args, project, ledger, pulls, heads, orcas):
    owned = {(row.issue, row.detail if row.kind == "worktree" else row.identity)
             for row in ledger if row.kind in ("worktree", "local_branch", "remote_branch")}
    in_use = branches_in_use(pulls)
    results, states = [], {}
    for issue in sorted({issue for issue, _ in owned}):
        branches = {branch for number, branch in owned if number == issue}
        if branches & in_use or args.branch is not None and args.branch not in branches:
            continue
        try:
            for number in sorted({number for number, branch in owned if branch in branches}):
                if number not in states:
                    states[number] = decision_issue(track, args.repo, number)
                if states[number].get("state") != "closed":
                    break
            else:
                clean = partial(clean_abandoned, project, issue, heads, orcas, set(), act=args.act,
                                check_unlanded=not_planned(states[issue]))
                results.extend(unleased(project, issue, clean))
        except TrackingError as error:
            results.append((f"keep owned resources for #{issue}: {error}", True))
    return results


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
