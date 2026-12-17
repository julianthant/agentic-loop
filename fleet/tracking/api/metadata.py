import json

from fleet.github.client import GitHub, GitHubError
from fleet.github.landing import LandingPulls
from fleet.loop.escalation import RED, timestamp
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.metadata import parse_body
from fleet.loop.run.rounds import METADATA_CHECK, metadata_failed_at
from fleet.store import LeaseNotFound, open_project
from fleet.store.ticket_groups import assignments
from fleet.tracking.poller.deadline import Deadline

from .ci_errors import PASSED
from .state import APIError

RECHECK_SECONDS = 8


def current_pull(pulls, failure, head):
    pull = pulls.find()
    if (not pull or pull["number"] not in failure["pulls"] or pull["headRefOid"] != head
            or pull["headRefName"] != pulls.branch or pull["autoMergeRequest"]):
        raise APIError(409, "The landing PR or its head changed.")
    return pull


def prepare_metadata(store, repo, number, body, owner, lock):
    with lock, store._transaction(immediate=True):
        if not store.handoff_owner(repo, number, **owner):
            raise LeaseNotFound("Expected a current coder lease.")
        current = store.ticket_round(repo, number)
        if (not current or current.source != "landing" or current.state != "coding"
                or current.branch != body["branch"] or current.worktree != body["worktree"]):
            raise APIError(409, "Expected the current metadata landing round.")
        failure = json.loads(current.failure or "{}")
        if not failure.get("metadata") or failure["head"] != current.head_sha:
            raise APIError(409, "Expected a failed metadata check on this head.")
        plan = assignments(store).get(number)
    try:
        desired = parse_body(number, body["prepare_metadata"], plan)
    except TrackingError as error:
        raise APIError(409, str(error)) from error
    if not desired or desired == (failure["failed_title"], failure["failed_body"]):
        raise APIError(409, "Correct pr-body.md before preparing metadata.")
    pulls = LandingPulls(repo, current.branch, failure["base"])
    try:
        if pulls.github.branch_head(repo, current.branch) != current.head_sha:
            raise APIError(409, "Prepare metadata before pushing the new head.")
        pull = current_pull(pulls, failure, current.head_sha)
        if (pull["title"], pull["body"]) != desired:
            try:
                pulls.rewrite(pull["number"], *desired)
            except GitHubError:
                pull = current_pull(pulls, failure, current.head_sha)
                if (pull["title"], pull["body"]) != desired:
                    raise
            else:
                pull = current_pull(pulls, failure, current.head_sha)
        if (pull["title"], pull["body"]) != desired:
            raise APIError(409, "GitHub did not confirm the corrected PR metadata.")
    except GitHubError as error:
        raise APIError(503, "Could not prepare the landing PR.") from error
    with lock, store._transaction(immediate=True):
        if not store.handoff_owner(repo, number, **owner):
            raise LeaseNotFound("The coder lease ended during preparation.")
        if not store.record_metadata_preparation(current, json.dumps(failure | {"prepared": True})):
            raise APIError(409, "The metadata round changed during preparation.")


def tree_change_base(tracking, repo, number, body):
    sha = body.get("pushed")
    if not sha:
        return None
    with open_project(tracking.project(repo).database) as store:
        current = store.ticket_round(repo, number)
    if not current or current.source != "landing" or current.branch != body["branch"]:
        return None
    failure = json.loads(current.failure or "{}")
    if not failure.get("metadata") or failure.get("head") in (sha, None):
        return None
    try:
        compared = GitHub().rest("GET", f"repos/{repo}/compare/{failure['head']}...{sha}")
    except GitHubError as error:
        raise APIError(503, "Could not compare the pushed head with the failed head.") from error
    return failure["head"], bool(compared.get("files")) if compared.get("status") == "ahead" else None


def metadata_recheck(tracking, current):
    if not current.failure or current.source != "ci":
        return None
    repo, sha, branch = current.repository, current.head_sha, current.branch
    failure = json.loads(current.failure)
    if failure["head"] != sha or not failure["pulls"]:
        return None
    failed_at = metadata_failed_at(failure["checks"] if "checks" in failure
                                   else failed_jobs(tracking, repo, *failure["run"]))
    if failed_at is None:
        return None
    pulls = LandingPulls(repo, branch, failure["base"])
    try:
        matching = [pull for pull in pulls.listed()
                    if pull["number"] in failure["pulls"]
                    and (pull["headRefOid"], pull["baseRefName"]) == (sha, failure["base"])]
        if len(matching) != 1:
            return None
        [pull] = matching
        if timestamp(pull.get("lastEditedAt")) <= failed_at:
            return None
        if any(
                row["bucket"] in ("fail", "cancel") and (row["name"], row["bucket"]) != (METADATA_CHECK, "fail")
                for row in pulls.required_checks(pull)[1]):
            return None
    except GitHubError as error:
        raise APIError(503, "Pull request unavailable") from error
    return json.dumps(failure | {"admitted": True, "at": failed_at})


def failed_jobs(tracking, repo, run_id, attempt):
    sample = readable(tracking.poller.attempt_jobs(repo, run_id, attempt, Deadline(RECHECK_SECONDS)))
    if sample["attempt"] != attempt:
        return []
    return [(job.get("name"), job.get("conclusion") in RED, job.get("completed_at"))
            for job in sample["jobs"] if job.get("conclusion") not in PASSED]


def readable(sample):
    if sample["error"] or sample["data"] is None:
        raise APIError(503, "CI jobs unavailable")
    return sample["data"]
