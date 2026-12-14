from fleet.github.client import GitHub, GitHubError
from fleet.loop.escalation import trusted
from fleet.loop.run.inputs import read_ticket
from fleet.store import open_project
from fleet.store.ci_skips import ci_skip, record_ci_skip

from .state import APIError

REASON_LIMIT = 1024


def heading(sha):
    return f"Task CI skipped for review on {sha}"


def write_ci_skip(tracking, repo, number, body):
    reason = body.get("reason")
    if body.keys() != {"reason"} or not isinstance(reason, str) or not 0 < len(reason.strip()) <= REASON_LIMIT:
        raise APIError(400, f"Expected a reason of 1 to {REASON_LIMIT} characters")
    reason = reason.strip()
    sample = tracking.issue(repo, number, fresh=True, caller="ci-skips")
    row = sample.get("data")
    if sample.get("stale") or not isinstance(row, dict):
        raise APIError(503, "Ticket state unavailable")
    ticket, info = read_ticket(row)
    if not ticket.open:
        raise APIError(409, f"#{number} is not open")
    if info.kind.casefold() == "ui":
        raise APIError(409, f"#{number} is a UI ticket; green task CI clears it, so it cannot skip task CI")
    database = tracking.project(repo).database
    with open_project(database) as store:
        state = store.ticket_round(repo, number)
        if state is None or state.state != "ci_pending" or not state.head_sha:
            raise APIError(409, f"#{number} has no pushed head waiting on task CI")
        if found := ci_skip(store, repo, number, state.head_sha):
            return {"issue": number, "sha": state.head_sha, "posted": False, "comment": found["comment"]}
    marker = heading(state.head_sha)
    posted = next((comment for comment in trusted(row.get("comments") or [])
                   if comment["body"].startswith(marker)), None)
    if posted:
        url = posted.get("html_url") or posted.get("url") or ""
    else:
        try:
            url = GitHub().comment(repo, number, f"{marker}\n\nReason: {reason}\n\n"
                                                 "This clears only this commit for review. Landing CI still runs.")
        except GitHubError as error:
            raise APIError(503, "Posting the reason on the issue failed") from error
    with open_project(database) as store:
        if not record_ci_skip(store, state, reason, url):
            raise APIError(409, f"#{number} moved off {state.head_sha[:10]}; run the command again")
    if tracking.accounts is not None:
        tracking.accounts.request_check("loop", follow_up=True)
    return {"issue": number, "sha": state.head_sha, "posted": posted is None, "comment": url}
