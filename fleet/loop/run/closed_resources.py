"""Read-only probes for a closed ticket without a merge receipt."""

from fleet.finish.owned import local_head
from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError

RETRY_INTERVAL = 15 * 60
DECISION_AFTER = 3


def finished(pull):
    return (pull.get("state") or "").lower() in ("merged", "closed")


def label(item):
    name = item.identity if item.kind in ("pr", "remote_branch", "local_branch") else f"on {item.host or 'loop host'}"
    return f"{item.kind} {name}"


def absent(project, item, orcas):
    orca = orcas[item.host]
    if item.kind == "local_branch":
        return local_head(project, orca, item) is None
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


def forget_absent(store, project, number, pulls, tracking, orcas, down, log, kept):
    repo = project.repository
    closed = {str(pull["number"]) for pull in pulls if finished(pull)}
    heads = None
    for item in store.owned(number):
        try:
            reason = "no matching merge proof"
            if item.kind == "pr":
                reason = "pull request closure unconfirmed"
                gone = item.identity in closed
            elif item.kind == "remote_branch":
                if heads is None:
                    heads = tracking.heads(repo)
                gone = item.identity not in heads
            elif item.host in down or item.host not in orcas:
                gone = False
                reason = f"host {item.host} is unavailable"
            else:
                gone = absent(project, item, orcas)
        except (GitHubError, OSError, OrcaError, TrackingError) as error:
            kept[item] = str(error)
            log(f"fleet loop: {repo}#{number}: cannot verify {item.kind}: {error}")
            continue
        if gone:
            store.forget_owned(item)
            log(f"fleet loop: {repo}#{number}: forgot {label(item)}")
        else:
            kept[item] = reason


def cleanup_flags(store, repo, states, sampled, jobs, reasons):
    flags = []
    for number, retry in store.cleanup_retries().items():
        if (retry["attempts"] < DECISION_AFTER or number in states
                or sampled.get(number, {}).get("state") == "open"):
            continue
        if retry["attempts"] == DECISION_AFTER and jobs.state((repo, "closed", number)) == "running":
            continue
        kept = reasons.get((repo, number), {})
        names = ", ".join(f"{label(item)}: {kept[item]}" for item in store.owned(number) if item in kept)
        if names:
            flags.append({"repository": repo, "issue": number, "tier": retry["tier"],
                          "condition": "cleanup", "at": retry["started"],
                          "reason": f"Closed ticket cleanup is waiting on {names}"})
    return flags
