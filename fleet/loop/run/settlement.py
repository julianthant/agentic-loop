import re
from functools import partial

from fleet.github.client import GitHub, GitHubError, gh
from fleet.post_signature import posted_by, same_post
from fleet.loop.decide import held_or_nonwork
from fleet.loop.escalation import trusted
from fleet.loop.issue import decision_issue
from fleet.loop.run.inputs import TrackingError, read_ticket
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
                 if same_post(comment.get("body"), body)), None)


def publish(read_comments, database, verdict, now):
    repo, issue, sha = verdict.repository, verdict.issue, verdict.sha
    with host_lock(f"verdict-{retry_id(f'{repo.casefold()}#{issue}')}"):
        with open_project(database) as store:
            current = store.canonical_verdict(repo, issue, sha)
        return publish_pending(read_comments, database, current, now)


def publish_pending(read_comments, database, verdict, now):
    body = verdict_body(verdict)
    repo, issue, sha = verdict.repository, verdict.issue, verdict.sha
    seen = read_comments()
    comments = trusted(seen)
    legacy = legacy_verdicts(comments, sha)
    if verdict.url or not agrees(verdict, legacy):
        return seen
    url = posted(comments, body) or next((found for _, _, found in legacy if found), None)
    if not url and verdict.post_started:
        if now - verdict.post_started >= VISIBILITY_SECONDS:
            hold(database, repo, issue, sha, publication_hold(sha))
        return seen
    sent = not url
    if sent:
        run = partial(comment_request, database, repo, issue, sha, now)
        with open_project(database) as store:
            by = posted_by(store.reviewer_route(verdict), "reviewer")
        url = GitHub(run=run).comment(repo, issue, body, by=by)
    with open_project(database) as store:
        store.publish_verdict(repo, issue, sha, url)
    if sent:
        return read_comments()
    return seen


def hold(database, repo, issue, sha, reason):
    with open_project(database) as store:
        state = store.ticket_round(repo, issue)
        if state and state.state in ("ci_pending", "ci_green", "reviewing") and state.head_sha == sha:
            store.hold_round(state, reason)


def reconcile_unleased(loop, project, state):
    def has_verdict(comments):
        return legacy_verdicts(trusted(comments), state.head_sha)

    pending = state.state == "ci_pending" and not state.blocked
    fresh = decision_issue(loop.tracking, *state.key, screen=has_verdict if pending else None)
    if pending and not has_verdict(fresh.get("comments") or []):
        return
    ticket, _ = read_ticket(fresh, loop.machine["tiers"])
    if ticket.open and not held_or_nonwork(ticket):
        return reconcile(loop.tracking, project.database, state, loop.clock(), comments=fresh.get("comments") or [])


def finish_review(loop, database, state, lease, report):
    key = (*state.key, lease.session.dispatch, lease.commit)
    attempt = loop.verdict_timeouts.pop(key, 0)
    timeout = "tracking GET issues: HTTP Error 504: issue read timed out waiting for issue details and links"
    while attempt < 3:
        try:
            return reconcile(loop.tracking, database, state, loop.clock(), session=lease.session, sha=lease.commit)
        except TrackingError as error:
            if report is None or str(error) not in (timeout, f"{timeout} (#{lease.issue})"):
                raise
            attempt += 1
            loop.jobs.publish({**report, "attempt": attempt, "error_class": "TrackingError",
                               "state": f"failed: TrackingError: {error}"})
            if attempt == 1:
                loop.verdict_timeouts[key] = attempt
                return
    with open_project(database) as store:
        if (state.head_sha != lease.commit or state.blocked
                or not store.posted_review(*state.key, lease.commit, lease.session)):
            return
    return reconcile(loop.tracking, database, state, loop.clock(), session=lease.session, sha=lease.commit,
                     read_comments=partial(loop.tracking.fresh_comments, *state.key))


def reconcile(tracking, database, state, now, *, session=None, sha=None, comments=None, read_comments=None):
    if read_comments is None:
        def read_comments():
            return decision_issue(tracking, *state.key).get("comments") or []

    sha = sha or state.head_sha
    if comments is None:
        comments = read_comments()
    outcome = decide(database, state, None, comments, sha, session)
    if outcome == "publish":
        with open_project(database) as store:
            verdict = store.canonical_verdict(state.repository, state.issue, sha)
        if verdict:
            comments = publish(read_comments, database, verdict, now)
            outcome = decide(database, state, None, comments, sha, session)
    if outcome == "wait" and (head := fresh_head(state.repository, state.branch)):
        outcome = decide(database, state, head, comments, sha, session)
    return outcome


def decide(database, state, head, comments, sha, session):
    with open_project(database) as store:
        return store.reconcile_verdict(state, head, legacy_verdicts(trusted(comments), sha), session)

