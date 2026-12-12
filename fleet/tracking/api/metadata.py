import json

from fleet.github.client import GitHubError
from fleet.github.landing import LandingPulls
from fleet.loop.run.metadata import parse_body
from fleet.store import LeaseNotFound

from .state import APIError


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
    desired = parse_body(number, body["prepare_metadata"])
    if not desired or desired[1] == failure.get("failed_body", ""):
        raise APIError(409, "Correct pr-body.md before preparing metadata.")
    pulls = LandingPulls(repo, current.branch, failure["base"])
    try:
        if pulls.github.branch_head(repo, current.branch) != current.head_sha:
            raise APIError(409, "Prepare metadata before pushing the new head.")
        pull = current_pull(pulls, failure, current.head_sha)
        live = pull["title"], pull["body"]
        already_published = "prepared" in failure and live == desired
        if not already_published:
            if failure.get("prepared") or live != (failure.get("failed_title"), failure.get("failed_body")):
                raise APIError(409, "The PR title or body changed. Reconcile the live edit before preparing metadata.")
            current = save_preparation(store, current, owner, lock, failure, prepared=False)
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
    save_preparation(store, current, owner, lock, failure, prepared=True)


def save_preparation(store, current, owner, lock, failure, *, prepared):
    with lock, store._transaction(immediate=True):
        if not store.handoff_owner(*current.key, **owner):
            raise LeaseNotFound("The coder lease ended during preparation.")
        updated = store.record_metadata_preparation(current, json.dumps(failure | {"prepared": prepared}))
        if not updated:
            raise APIError(409, "The metadata round changed during preparation.")
        return updated


def confirm_handback(current, body):
    failure = json.loads(current.failure)
    if not failure.get("prepared"):
        raise APIError(409, "Confirm this round with fleet done --prepare-metadata before pushing.")
    desired = parse_body(current.issue, body.get("pr_body", ""))
    if not desired or desired[1] == failure.get("failed_body"):
        raise APIError(409, "Hand back the corrected pr-body.md.")
    pulls = LandingPulls(current.repository, current.branch, failure["base"])
    try:
        pull = current_pull(pulls, failure, body["pushed"])
    except GitHubError as error:
        raise APIError(503, "Could not confirm the landing PR.") from error
    if (pull["title"], pull["body"]) != desired:
        raise APIError(409, "The live PR does not match pr-body.md.")
    return current.failure
