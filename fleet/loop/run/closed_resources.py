"""Read-only probes for a closed ticket without a merge receipt."""

from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError


def absent(item, orcas, down):
    if item.host in down or item.host not in orcas:
        return False
    orca = orcas[item.host]
    if item.kind == "terminal":
        return not orca.terminal_alive(item.identity)
    if item.kind == "worktree":
        try:
            orca.call("worktree", "show", "--worktree", f"path:{item.identity}")
        except OrcaError as error:
            if error.code == "selector_not_found":
                return True
            raise
    return False


def forget_absent(store, repo, number, pulls, tracking, orcas, down, log):
    closed = {str(pull["number"]) for pull in pulls if pull.get("state", "").lower() == "closed"}
    heads = None
    for item in store.owned(number):
        try:
            if item.kind == "pr":
                gone = item.identity in closed
            elif item.kind == "remote_branch":
                if heads is None:
                    heads = tracking.heads(repo)
                gone = item.identity not in heads
            else:
                gone = absent(item, orcas, down)
        except (OrcaError, TrackingError) as error:
            log(f"fleet loop: {repo}#{number}: cannot verify {item.kind}: {error}")
            continue
        if gone:
            store.forget_owned(item)
            log(f"fleet loop: {repo}#{number}: forgot {item.kind} {item.identity}")
