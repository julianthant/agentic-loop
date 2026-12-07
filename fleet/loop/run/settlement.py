from fleet.github.client import GitHub, GitHubError
from fleet.loop.escalation import trusted
from fleet.store import open_project
from fleet.store.verdicts import legacy_verdicts, verdict_body


def fresh_head(repo, branch):
    try:
        return GitHub().branch_head(repo, branch)
    except GitHubError:
        return None


def posted(comments, body):
    return next((comment.get("html_url") for comment in trusted(comments)
                 if (comment.get("body") or "").strip() == body.strip()), None)


def publish(tracking, database, verdict):
    body = verdict_body(verdict)
    repo, issue, sha = verdict.repository, verdict.issue, verdict.sha
    url = posted(tracking.fresh_issue(repo, issue).get("comments") or [], body)
    if not url:
        with open_project(database) as store:
            claimed = store.claim_verdict_publication(repo, issue, sha)
        if not claimed:
            return False
        url = GitHub().comment(repo, issue, body)
    with open_project(database) as store:
        store.publish_verdict(repo, issue, sha, url)
    return True


def green_evidence(tracking, state):
    comments = tracking.fresh_issue(state.repository, state.issue).get("comments") or []
    return fresh_head(state.repository, state.branch), legacy_verdicts(trusted(comments), state.head_sha)
