"""fleet cleanup: list, or with --act remove, the worktrees and branches that merged tickets left behind.

A worktree is removed only when its head is the head of a merged pull request or the branch head on
GitHub; any other worktree is kept and reported. Orca refuses to remove a worktree with local changes.
"""

import sys
import time

from fleet.cli.track import TrackingError, api, session_arguments
from fleet.orca import Orca, OrcaError
from fleet.orca.adapter import TERMINAL_GONE

GONE = TERMINAL_GONE
WAIT_SECONDS, POLL_SECONDS = 3600, 10
sleep, clock = time.sleep, time.monotonic


def add_parser(verbs):
    parser = verbs.add_parser("cleanup", help="list, or with --act remove, worktrees left by merged tickets")
    session_arguments(parser, ("repo",))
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
        found = leftovers(orca, args.repo, args.branch)
    except (OrcaError, TrackingError) as error:
        return fail(str(error))
    code = 0
    for row in found:
        if not row["proven"]:
            print(f"keep {row['path']}: head {row['head'][:7]} of {row['branch']} is not on GitHub")
            code = 1
        elif not args.act:
            print(f"would remove {row['path']} and branch {row['branch']}")
        else:
            try:
                orca.call("worktree", "rm", "--worktree", f"path:{row['path']}", "--delete-branch")
                print(f"removed {row['path']} and branch {row['branch']}")
            except OrcaError as error:
                print(f"keep {row['path']}: {error}")
                code = 1
    return code


def released(orca, terminal):
    deadline = clock() + WAIT_SECONDS
    while clock() < deadline:
        try:
            # Orca keeps a closed terminal's record: the show succeeds and says it is no longer connected.
            if orca.call("terminal", "show", "--terminal", terminal).get("terminal", {}).get("connected") is False:
                return True
        except OrcaError as error:
            if error.code in GONE:
                return True
        sleep(POLL_SECONDS)
    return False


def leftovers(orca, repo, branch=None):
    """Return the worktrees of repo on branches with a merged pull request, each with whether its head is proven."""
    pulls, heads = sample("pulls", repo), sample("heads", repo)
    merged = {}
    for pull in pulls.values():
        head = pull.get("head") or {}
        if pull.get("merged_at") and ((head.get("repo") or {}).get("full_name") or "").casefold() == repo.casefold():
            merged.setdefault(head["ref"], set()).add(head["sha"])
    listing = orca.call("worktree", "list", "--limit", "1000")
    if listing.get("truncated"):
        raise OrcaError("worktree list was truncated")
    rows = []
    for worktree in listing.get("worktrees") or []:
        name = (worktree.get("branch") or "").removeprefix("refs/heads/")
        if (worktree.get("isMainWorktree") or name not in merged or branch not in (None, name)
                or (worktree.get("projectId") or "").casefold() != f"github:{repo}".casefold()):
            continue
        head = worktree.get("head") or ""
        rows.append({"path": worktree["path"], "branch": name, "head": head,
                     "proven": bool(head) and (head in merged[name] or heads.get(name) == head)})
    return rows


def sample(route, repo):
    reply = api(route, repo=repo)
    if reply.get("stale") or not isinstance(reply.get("data"), dict):
        raise TrackingError(f"{route} are not available from tracking yet")
    return reply["data"]


def fail(message):
    print(f"fleet cleanup: {message}", file=sys.stderr)
    return 1
