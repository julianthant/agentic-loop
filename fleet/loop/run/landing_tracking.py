import json
import re
from threading import Lock

from fleet.loop.decide import base_red
from fleet.loop.issue import decision_issue
from fleet.loop.run import file_evidence, metadata, rounds
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.ticket_groups import verify_group
from fleet.store import open_project

_FRESH = frozenset({"", "0", "False", "None"})
_REPEATS = {}
_READS = {}


def fresh_issue(tracking, repo, issue):
    with _READS.setdefault(repo, Lock()):
        return decision_issue(tracking, repo, issue)


def check_group(tracking, repo, row, pull, store):
    if plan := row.get("assignment"):
        number = pull["number"] if pull else 0
        if any(item.kind == "pr" and item.identity != str(number) for item in store.owned(row["number"])):
            raise TrackingError("Restore the ticket's original pull request before continuing")
        return verify_group(tracking, repo, row, plan, pull=number)


def _retryable(error, no_base):
    text = str(error)
    stale = re.search(r"; stale ([^;]*); error ", text)
    return type(error) is TrackingError and text != no_base and (stale is None or stale[1] in _FRESH)


def retry_tracking(work, state, no_base):
    key = (state.repository, state.issue)
    try:
        work()
    except TrackingError as error:
        if not _retryable(error, no_base):
            _REPEATS.pop(key, None)
            raise
        mark = (state.state, state.head_sha, state.dispatch, state.updated_at, state.worktree, str(error))
        seen = _REPEATS.get(key)
        count = seen[1] + 1 if seen and seen[0] == mark else 1
        _REPEATS[key] = (mark, count)
        if count < 3:
            return
        raise
    _REPEATS.pop(key, None)


def latest_landing_run(tracking, state, workflow):
    return rounds.latest_run(tracking.commit_runs(state.repository, state.head_sha).values(), state, workflow)


def landing_runs(loop, state):
    repo = state.repository
    workflow = loop.tracking.task_workflow(repo)
    runs = loop.tracking.commit_runs(repo, state.head_sha).values()
    sample = rounds.latest_run(runs, state, workflow)
    if not sample and not metadata.carried_ci(state):
        loop.missing_landing_ci[state.key] = state.head_sha
    else:
        loop.missing_landing_ci.pop(state.key, None)
    return workflow, runs, sample


def snapshot(tracking, repo, branch, sha, *, base, run=None, jobs=None):
    runs = tracking.commit_runs(repo, sha).values()
    latest = base_red.latest_runs(runs, branch, sha, base=base)
    return {path: (item, jobs if jobs is not None and item == run else tracking.jobs(repo, item["id"]))
            for path, item in latest.items()}


def park(tracking, state, project, run=None, jobs=None, rows=(), required=None, errors=None):
    branch = project.base_branch
    base = state.landing_base
    if run is None and not rows:
        return None, {}
    repo = state.repository
    tip = base or tracking.heads(repo).get(branch)
    if not tip:
        return None, {}
    samples = snapshot(tracking, repo, state.branch, state.head_sha, base=False, run=run, jobs=jobs)
    keys = base_red.failures(samples, run)
    if not keys:
        return None, {}
    workflows = snapshot(tracking, repo, branch, tip, base=True)
    if workflows:
        if not base or not base_red.also_red(base_red.results(workflows), keys):
            return None, {}
        candidate = base_red.park(base, keys)
    else:
        if any(item.get("head_branch") == branch and item.get("event") != "pull_request"
               for item in tracking.runs(repo).values()):
            return None, {}
        reports = {run["id"]: errors} if run and errors is not None else {}
        candidate = file_evidence.park(tracking, project, state, tip, samples, keys, reports)
        if not candidate[0]:
            return None, {}
    if required:
        pulls, pull, stale = required
        _, checks = pulls.required_checks(pull)
        rows = [row for row in checks if row["bucket"] in ("fail", "cancel") and not stale(row)]
    if not base_red.required_proven(samples, keys, rows):
        return None, {}
    return candidate


def resume(loop, project, state):
    saved = json.loads(state.failure or "{}").get("base_red") or {}
    head = loop.tracking.heads(project.repository).get(project.base_branch)
    if saved.get("files"):
        green = file_evidence.recovered(loop, project, state, saved, head)
    else:
        if not head or head == saved.get("base") or not saved.get("checks"):
            return
        samples = snapshot(loop.tracking, state.repository, project.base_branch, head, base=True)
        green = base_red.green(base_red.results(samples), saved["checks"])
    if green:
        with open_project(project.database) as store:
            if store.match_unleased_round(state):
                store.hold_round(state, None, replace=state.blocked)
