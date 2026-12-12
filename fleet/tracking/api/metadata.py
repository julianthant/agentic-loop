import json

from fleet.github.client import GitHubError
from fleet.github.landing import LandingPulls
from fleet.loop.escalation import timestamp
from fleet.loop.run.metadata import parse_body, receipt, revision

from .state import APIError


def current_pull(pulls, failure, head):
    pull = pulls.find()
    if (not pull or pull["number"] not in failure["pulls"] or pull["headRefOid"] != head
            or pull["headRefName"] != pulls.branch or pull["autoMergeRequest"]):
        raise APIError(409, "The landing PR or its head changed.")
    return pull


def prepare_metadata(store, repo, number, body, owner):
    with store.owned_lease(number, "coder", **owner):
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
        pull = current_pull(pulls, failure, current.head_sha)
        live = revision(pull["title"], pull["body"])
        if live == proposed == failure.get("prepared_revision"):
            return
        elif live == failure["metadata_revision"] and not failure.get("prepared_revision"):
            if pull["body"] == desired[1]:
                raise APIError(409, "Correct the body in pr-body.md before preparing metadata.")
            response = pulls.rewrite(pull["number"], *desired)
            at = timestamp(response.get("updated_at"))
            pull = current_pull(pulls, failure, current.head_sha)
        else:
            raise APIError(409, "The PR changed before metadata preparation.")
        if (pull["title"], pull["body"]) != desired:
            raise APIError(409, "GitHub did not confirm the corrected PR metadata.")
    except GitHubError as error:
        raise APIError(503, "Could not prepare the landing PR.") from error
    saved = receipt(pull["number"], at, current.head_sha, *desired)
    with store.owned_lease(number, "coder", **owner):
        if not store.record_metadata_preparation(current, json.dumps(failure | {"prepared_revision": proposed}), saved):
            raise APIError(409, "The metadata round changed during preparation.")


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
    if revision(pull["title"], pull["body"]) != proposed:
        raise APIError(409, "The PR changed after metadata preparation.")
    return current.failure
