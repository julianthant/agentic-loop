"""Numbered issue reads for Fleet decisions."""


def decision_issue(tracking, repo, number, *, screen=None):
    """Only a fresh read can supply comments. A negative screen keeps the row for status checks."""
    if screen is not None:
        row = tracking.issue(repo, number)
        comments = row.get("comments") or []
        if isinstance(comments, list) and not screen(comments):
            return row | {"comments": None}
    return tracking.fresh_issue(repo, number)


def issue_state(tracking, repo, number):
    return (tracking.issue(repo, number) or {}).get("state")
