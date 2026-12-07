"""Publish a recorded verdict, read the authoritative branch head and settle a retired reviewer."""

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
    url = posted(tracking.fresh_issue(verdict.repository, verdict.issue).get("comments") or [], body)
    url = url or GitHub().comment(verdict.repository, verdict.issue, body)
    with open_project(database) as store:
        return store.publish_verdict(verdict.repository, verdict.issue, verdict.sha, url)


def green_evidence(tracking, state):
    comments = tracking.fresh_issue(state.repository, state.issue).get("comments") or []
    return fresh_head(state.repository, state.branch), legacy_verdicts(trusted(comments), state.head_sha)
