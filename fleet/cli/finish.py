"""fleet finish: after the PR merges, end the ticket and remove what its coder used.

It refuses, changing nothing, until tracking shows the ticket's pull request merged. Then it deletes
this session's lease row after closing its spawned terminals, sets the card Done and clears its
Agent state (the claim), Agent and Step, and sends the one final report. A terminal in the main
checkout removes the worktree and branch after this session's terminal closes.
"""

import os
import shlex
import sys
from pathlib import Path

from fleet.cli.advise import release
from fleet.cli.cleanup import leftovers, sample
from fleet.cli.close_spawned import close_spawned
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.cli.watch import FLEET
from fleet.config.project import ConfigError, load_project
from fleet.finish import remove_material
from fleet.github.client import GitHub, GitHubError
from fleet.loop.run.advisor import advisor_lock, advisor_paths
from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import retry_id
from fleet.orca.launch import launched

CARD = (("status", "Done"), ("stage", None), ("agent", None), ("step", None))


def add_parser(verbs):
    parser = verbs.add_parser("finish", help="end a merged ticket: card Done, lease deleted, report, worktree removed")
    session_arguments(parser, ("repo", "issue"))
    parser.add_argument("--task-id", help="Orca task id for the final report")
    parser.set_defaults(run_finish=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    where = {"repo": args.repo, "number": args.issue}
    orca = Orca(timeout=60)
    try:
        issue = api("issues", **where)["data"]
        pull = issue.get("pull_request") or {}
        if not (pull.get("merged_at") or pull.get("state") == "MERGED"):
            return fail(f"#{args.issue} has no merged pull request; nothing changed")
        branch = (pull.get("head") or {}).get("ref")
        if not branch:
            return fail(f"tracking has no details of pull request #{pull.get('number')} yet; nothing changed")
        worktrees = leftovers(orca, args.repo, branch)
        with advisor_lock(args.repo, args.issue):
            leases = api("leases", **where)
            advisor = next((row for row in leases if row["role"] == "advisor"), None)
            db = os.environ.get("FLEET_DB") or Path(os.environ.get("FLEET_PROJECT") or ".") / "roadmap/project.sqlite3"
            _, pending = advisor_paths(db, args.issue)
            close_spawned(orca, leases, owner, include_live=True, allow_missing=advisor is None and not pending.exists())
            release(orca, advisor, db, where)
            # The lease delete proves this session owns the ticket before its card changes.
            api("leases", {"action": "delete", "role": "coder", **owner}, **where)
        for field, value in CARD:
            api("cards", {"field": field, "value": value}, **where)
        remote = delete_remote(args.repo, branch, (pull.get("head") or {}).get("sha"))
        remove_work(args.repo, args.issue)
    except (TrackingError, OrcaError, GitHubError, ConfigError, OSError, ValueError) as error:
        return fail(str(error))
    kept = [f"kept {row['path']}: head {row['head'][:7]} is not on GitHub" for row in worktrees if not row["proven"]]
    body = (f"Pull request #{pull['number']} merged as {pull.get('merge_commit_sha') or 'a merge commit'}; "
            f"card Done, claim released, lease deleted{remote}. "
            + (" ".join(kept) if kept else f"Worktree and branch {branch} are removed once this session ends."))
    try:
        if not launched(owner["dispatch"]):
            orca.call("orchestration", "send", "--type", "worker_done", "--outcome", "succeeded",
                      "--from", owner["terminal"], "--dispatch-id", owner["dispatch"],
                      *(("--task-id", args.task_id) if args.task_id else ()),
                      "--subject", f"#{args.issue} merged", "--body", body,
                      "--retry-request", retry_id(f"fleet-finish:{args.repo}#{args.issue}:{owner['dispatch']}"))
        if worktrees and not kept:
            remover(orca, args.repo, branch, owner["terminal"])
        print(body, flush=True)
        orca.close_terminal(owner["terminal"])
    except OrcaError as error:
        return fail(str(error))
    return 1 if kept else 0


def remove_work(repo, number):
    """Remove the ticket's progress folder and evidence, and the feature's spec after its last ticket."""
    root = Path(os.environ.get("FLEET_PROJECT") or ".")
    work_dir = load_project(root).get("work_dir") if (root / "fleet.toml").is_file() else None
    if work_dir:
        title = api("issues", repo=repo, number=number)["data"].get("title") or ""
        sample = api("issues", repo=repo)
        if sample.get("stale") or not isinstance(sample.get("data"), list):
            raise TrackingError(f"tracking has no fresh issues for {repo}; rerun fleet finish")
        remove_material(root, work_dir, number, title, sample["data"])


def delete_remote(repo, branch, merged_head):
    """Delete the task branch on GitHub while it still holds the merged head; return a clause for the report."""
    head = sample("heads", repo).get(branch)
    if head is None:
        return ""
    if head != merged_head:
        return f", remote branch {branch} kept: its head is not the merged head"
    GitHub().delete_branch(repo, branch, Path(os.environ.get("FLEET_PROJECT") or "."))
    return f", remote branch {branch} deleted"


def remover(orca, repo, branch, terminal):
    """Open a terminal in the main checkout that waits for terminal to close, then removes branch's worktree."""
    listing = orca.call("worktree", "list", "--limit", "1000")
    main = next((row["path"] for row in listing.get("worktrees") or [] if row.get("isMainWorktree")
                 and (row.get("projectId") or "").casefold() == f"github:{repo}".casefold()), None)
    if not main:
        raise OrcaError(f"no main checkout of {repo}; run `fleet cleanup --repo {repo} --act` there")
    api_url = os.environ.get("FLEET_API_URL")
    command = [*(("env", f"FLEET_API_URL={api_url}") if api_url else ()), str(FLEET), "cleanup",
               "--repo", repo, "--branch", branch, "--act", "--after", terminal]
    orca.call("terminal", "create", "--worktree", f"path:{main}", "--title", f"cleanup {branch}"[:60],
              "--command", f"{shlex.join(command)}; exit", "--keep-open")


def fail(message):
    print(f"fleet finish: {message}", file=sys.stderr)
    return 1
