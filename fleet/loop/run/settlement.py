import re
from functools import partial

from fleet.github.client import GitHub, GitHubError, gh
from fleet.loop.escalation import trusted
from fleet.orca.adapter import retry_id
from fleet.orca.custody import host_lock
from fleet.store import open_project
from fleet.store.tickets import agrees
from fleet.store.verdicts import legacy_verdicts, publication_hold, verdict_body

VISIBILITY_SECONDS = 120
POST_REJECTED = re.compile(rb"^gh: .* \(HTTP (?:400|401|403|404|410|422|429)\)\s*$", re.MULTILINE)


class CommentRefused(GitHubError):
    pass


def comment_request(database, repo, issue, sha, now, args, payload):
    with open_project(database) as store:
        store.mark_verdict_post(repo, issue, sha, now)
    try:
        result = gh(args, payload)
        if result.returncode and POST_REJECTED.search(result.stderr):
            raise CommentRefused(result.stderr.decode(errors="replace").strip())
        return result
    except GitHubError as error:
        if isinstance(error, CommentRefused) or isinstance(error.__cause__, OSError):
            with open_project(database) as store:
                store.mark_verdict_post(repo, issue, sha, 0)
        raise


def fresh_head(repo, branch):
    try:
        return GitHub().branch_head(repo, branch)
    except GitHubError:
        return None


def posted(comments, body):
    return next((comment.get("html_url") for comment in trusted(comments)
                 if (comment.get("body") or "").strip() == body.strip()), None)


def publish(tracking, database, verdict, now):
    repo, issue, sha = verdict.repository, verdict.issue, verdict.sha
    with host_lock(f"verdict-{retry_id(f'{repo.casefold()}#{issue}')}"):
        with open_project(database) as store:
            current = store.canonical_verdict(repo, issue, sha)
        return bool(current.url) or publish_pending(tracking, database, current, now)


def publish_pending(tracking, database, verdict, now):
    body = verdict_body(verdict)
    repo, issue, sha = verdict.repository, verdict.issue, verdict.sha
    comments = trusted(tracking.fresh_issue(repo, issue).get("comments") or [])
    legacy = legacy_verdicts(comments, sha)
    if not agrees(verdict, legacy):
        return False
    url = posted(comments, body) or next((found for _, _, found in legacy if found), None)
    if not url and verdict.post_started:
        if now - verdict.post_started >= VISIBILITY_SECONDS:
            hold(database, repo, issue, sha, publication_hold(sha))
        return False
    if not url:
        run = partial(comment_request, database, repo, issue, sha, now)
        url = GitHub(run=run).comment(repo, issue, body)
    with open_project(database) as store:
        store.publish_verdict(repo, issue, sha, url)
    return True


def hold(database, repo, issue, sha, reason):
    with open_project(database) as store:
        state = store.ticket_round(repo, issue)
        if state and state.state in ("ci_pending", "ci_green", "reviewing") and state.head_sha == sha:
            store.hold_round(state, reason)


def reconcile(tracking, database, state, now, *, session=None, sha=None, comments=None):
    sha = sha or state.head_sha
    if comments is None:
        comments = tracking.fresh_issue(state.repository, state.issue).get("comments") or []
    outcome = decide(database, state, None, comments, sha, session)
    if outcome == "publish":
        with open_project(database) as store:
            verdict = store.canonical_verdict(state.repository, state.issue, sha)
        if not verdict or not publish(tracking, database, verdict, now):
            return outcome
        comments = tracking.fresh_issue(state.repository, state.issue).get("comments") or []
        outcome = decide(database, state, None, comments, sha, session)
    if outcome == "wait" and (head := fresh_head(state.repository, state.branch)):
        outcome = decide(database, state, head, comments, sha, session)
    return outcome


def decide(database, state, head, comments, sha, session):
    with open_project(database) as store:
        return store.reconcile_verdict(state, head, legacy_verdicts(trusted(comments), sha), session)


def green_evidence(tracking, state):
    comments = tracking.fresh_issue(state.repository, state.issue).get("comments") or []
    return fresh_head(state.repository, state.branch), legacy_verdicts(trusted(comments), state.head_sha)
