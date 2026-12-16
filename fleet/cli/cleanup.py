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
from fleet.finish.cleanup import clean_worktrees, closed_worktree_leftovers, worktree_leftovers, worktree_listing
from fleet.finish.owned import clean_abandoned, clean_owned, not_planned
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
        results, ledger_branches = finish_ledger(args, orca, pulls, heads)
        legacy = [pull for pull in pulls.values() if (pull.get("head") or {}).get("ref") not in ledger_branches]
        listing = worktree_listing(orca)
        found = worktree_leftovers(orca, args.repo, legacy, heads, args.branch, listing)
        taken = {row["path"] for row in found}
        found += [row for row in closed_worktrees(args, listing, pulls, heads, ledger_branches)
                  if row["path"] not in taken]
    except (ConfigError, OrcaError, StoreError, TrackingError) as error:
        return fail(str(error))
    results.extend(clean_worktrees(orca, found, act=args.act))
    for message, _ in results:
        print(message)
    return int(any(failed for _, failed in results))


def closed_worktrees(args, listing, pulls, heads, ledger_branches):
    base = base_branch(args)
    if base is None:
        return []
    states = {}

    def closed(branch):
        if branch in ledger_branches:
            return False
        if branch not in states:
            states[branch] = ticket_closed(args.repo, branch)
        return states[branch]

    return closed_worktree_leftovers(listing, args.repo, pulls.values(), heads, closed, base, args.branch)


def base_branch(args):
    root = args.project.resolve()
    if not (root / "fleet.toml").is_file():
        return None
    config = load_project(root)
    if config["repository"].casefold() != args.repo.casefold():
        return None
    return config["base_branch"]


def ticket_closed(repo, branch):
    parts = branch.split("/")
    if len(parts) == 2 and parts[1].isdigit():
        number = parts[1]
    elif len(parts) == 3:
        rows = api("issue-lookup", repo=repo, prefix=f"{parts[1]} / {parts[2]}:")
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            return False
        number = rows[0].get("number")
    else:
        return False
    issue = api("issues", repo=repo, number=number).get("data")
    return isinstance(issue, dict) and issue.get("state") == "closed" and not issue.get("leases")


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
                              hosts=hosts)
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
    results.extend(finish_abandoned(args, project, ledger, pulls, heads, orcas))
    return results, branches


def finish_abandoned(args, project, ledger, pulls, heads, orcas):
    owned = {(row.issue, row.detail if row.kind == "worktree" else row.identity)
             for row in ledger if row.kind in ("worktree", "local_branch", "remote_branch")}
    in_use = {(pull.get("head") or {}).get("ref") for pull in pulls.values()
              if merged(pull) or (pull.get("state") or "").lower() != "closed"}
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
