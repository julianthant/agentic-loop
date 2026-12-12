import json

from fleet.github.client import GitHubError
from fleet.github.landing import LandingPulls
from fleet.loop.escalation import timestamp
from fleet.loop.run.metadata import confirmed_revision, edit_history, parse_body, receipt, revision, revision_at
from fleet.store import LeaseNotFound

from .state import APIError


def current_pull(pulls, failure, head):
    pull = pulls.find()
    if (not pull or pull["number"] not in failure["pulls"] or pull["headRefOid"] != head
            or pull["headRefName"] != pulls.branch or pull["autoMergeRequest"]):
        raise APIError(409, "The landing PR or its head changed.")
    return pull


def save_preparation(store, current, owner, lock, failure, saved=None):
    with lock, store._transaction(immediate=True):
        if not store.handoff_owner(*current.key, **owner):
            raise LeaseNotFound("The coder lease ended during preparation.")
        updated = store.record_metadata_preparation(current, json.dumps(failure), saved)
        if not updated:
            raise APIError(409, "The metadata round changed during preparation.")
        return updated


def prepare_metadata(store, repo, number, body, owner, lock):
    with lock, store._transaction(immediate=True):
        if not store.handoff_owner(repo, number, **owner):
            raise LeaseNotFound("Expected a current coder lease.")
        current = store.ticket_round(repo, number)
        if (not current or current.source != "landing" or current.state != "coding"
                or current.branch != body["branch"] or current.worktree != body["worktree"]):
            raise APIError(409, "Expected the current metadata landing round.")
        failure = json.loads(current.failure or "{}")
        if not failure.get("metadata_revision") or failure["head"] != current.head_sha:
            raise APIError(409, "Expected a failed metadata check on this head.")
    desired = parse_body(number, body["prepare_metadata"])
    proposed = revision(*desired) if desired else None
    if not proposed or proposed == failure["metadata_revision"]:
        raise APIError(409, "Correct pr-body.md before preparing metadata.")
    pulls = LandingPulls(repo, current.branch, failure["base"])
    try:
        if pulls.github.branch_head(repo, current.branch) != current.head_sha:
            raise APIError(409, "Prepare metadata before pushing the new head.")
        pull = current_pull(pulls, failure, current.head_sha)
        live = revision(pull["title"], pull["body"])
        if proposed == failure.get("prepared_revision") and confirmed_revision(pull, failure):
            save_preparation(store, current, owner, lock, failure)
            return
        if live == proposed == failure.get("pending_revision"):
            at = revision_at(pull)
        elif live == failure["metadata_revision"] and not failure.get("prepared_revision"):
            if pull["body"] == desired[1]:
                raise APIError(409, "Correct the body in pr-body.md before preparing metadata.")
            current = save_preparation(store, current, owner, lock, failure | {"pending_revision": proposed})
            response = pulls.rewrite(pull["number"], *desired)
            at = timestamp(response.get("updated_at"))
            pull = current_pull(pulls, failure, current.head_sha)
        else:
            raise APIError(409, "The PR changed before metadata preparation.")
        if (pull["title"], pull["body"]) != desired:
            raise APIError(409, "GitHub did not confirm the corrected PR metadata.")
    except GitHubError as error:
        raise APIError(503, "Could not prepare the landing PR.") from error
    history = edit_history(pull)
    if not history:
        raise APIError(409, "GitHub did not confirm the PR edit history.")
    saved = receipt(pull["number"], at, current.head_sha, *desired)
    failure.pop("pending_revision", None)
    save_preparation(store, current, owner, lock, failure | {"prepared_revision": proposed, "edit_history": history}, saved)


def confirmed_metadata(current, body):
    failure = json.loads(current.failure)
    proposed = failure.get("prepared_revision")
    if current.branch != body["branch"] or current.worktree != body["worktree"] or failure["head"] != current.head_sha:
        raise APIError(409, "The metadata round changed before handback.")
    if not proposed or proposed != body.get("pr_revision"):
        raise APIError(409, "Run fleet done --prepare-metadata with the corrected pr-body.md before pushing.")
    pulls = LandingPulls(current.repository, current.branch, failure["base"])
    try:
        pull = current_pull(pulls, failure, body["pushed"])
    except GitHubError as error:
        raise APIError(503, "Could not confirm the landing PR.") from error
    if not confirmed_revision(pull, failure):
        raise APIError(409, "The PR changed after metadata preparation.")
    return current.failure
