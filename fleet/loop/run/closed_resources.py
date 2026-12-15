"""Read-only probes for a closed ticket without a merge receipt."""

from contextlib import contextmanager
from pathlib import Path

from fleet.finish.owned import HOSTLESS, branch_head, not_planned, unlanded
from fleet.github.client import GitHubError
from fleet.loop.run.inputs import TrackingError
from fleet.orca import OrcaError
from fleet.store import StoreError, open_project

RETRY_INTERVAL = 15 * 60
DECISION_AFTER = 3


def finished(pull):
    return (pull.get("state") or "").lower() in ("merged", "closed")


def label(item):
    name = item.identity if item.kind in ("pr", "remote_branch", "local_branch") else f"on {item.host or 'loop host'}"
    return f"{item.kind} {name}"


@contextmanager
def cleanup_attempt(project, number, reasons):
    kept = {}
    try:
        yield kept
    except (TrackingError, OrcaError, StoreError, OSError) as error:
        with open_project(project.database) as store:
            if number in store.cleanup_retries():
                for item in store.owned(number):
                    kept.setdefault(item, str(error))
        raise
    finally:
        if kept:
            reasons[project.repository, number] = kept


def forget_absent(store, project, ticket, pulls, tracking, orcas, down, log, kept):
    number = ticket["number"]
    repo = project.repository
    closed = {str(pull["number"]) for pull in pulls if finished(pull)}
    heads = None
    for item in store.owned(number):
        try:
            reason = "no matching merge proof"
            if item.kind == "pr":
                reason = "pull request closure unconfirmed"
                gone = item.identity in closed
            elif item.kind == "advisor":
                reason = "checkout still exists without matching merge proof"
                try:
                    Path(item.identity).lstat()
                    gone = False
                except FileNotFoundError:
                    gone = True
            elif item.kind not in HOSTLESS and (item.host in down or item.host not in orcas):
                gone = False
                reason = f"host {item.host} is unavailable"
            elif item.kind in ("worktree", "local_branch", "remote_branch"):
                if item.kind == "remote_branch" and heads is None:
                    heads = tracking.heads(repo)
                head = branch_head(project, item, orcas, heads)
                gone = head is None
                if not gone and not_planned(ticket) and unlanded(project, item, orcas, head):
                    kept[item] = None
                    continue
            else:
                gone = item.kind == "terminal" and not orcas[item.host].terminal_alive(item.identity)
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
    flags, unprobed = [], []
    for number, retry in store.cleanup_retries().items():
        if (retry["attempts"] < DECISION_AFTER or number in states
                or sampled.get(number, {}).get("state") == "open"):
            continue
        flag = {"repository": repo, "issue": number, "tier": retry["tier"],
                "condition": "cleanup", "at": retry["started"]}
        kept = reasons.get((repo, number))
        if kept is None:
            unprobed.append(flag)
            continue
        if retry["attempts"] == DECISION_AFTER and jobs.state((repo, "closed", number)) == "running":
            continue
        names = ", ".join(f"{label(item)}: {kept[item]}" for item in store.owned(number) if kept.get(item))
        if names:
            flags.append({**flag, "reason": f"Closed ticket cleanup is waiting on {names}"})
    return flags, unprobed
