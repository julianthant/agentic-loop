"""Repository feeds with independent, complete-page checkpoints."""

from datetime import datetime, timezone

from .quota import BudgetReached, PollUnavailable

RECONCILE = 3600


class Feed:
    def __init__(self):
        self.full_at = 0
        self.since = None
        self.data = {}
        self.resumed = False

    def refresh(self, start, full, changes, merge, *, recovering=False):
        resumed, self.resumed = self.resumed, False
        if recovering and self.since is not None:
            rows = changes(self.since)
            try:
                baseline = full()
            except BudgetReached:
                baseline = self.data
                self.full_at = start
            else:
                self.full_at = start + RECONCILE
            data = merge(baseline, rows)
        elif self.since is None or (start >= self.full_at and not resumed):
            data = full()
            self.full_at = start + RECONCILE
        else:
            data = merge(self.data, changes(self.since))
            if data == self.data:
                return self.data
        self.since = datetime.fromtimestamp(int(start) - 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.data = data
        return data


def discussions(before, rows, repository):
    prefix = f"https://api.github.com/repos/{repository}/issues/".casefold()
    updates = {}
    for row in rows:
        url = row.get("issue_url")
        if (not isinstance(url, str) or not url.casefold().startswith(prefix)
                or not url[len(prefix):].isdecimal() or type(row.get("id")) is not int):
            raise PollUnavailable("Invalid repository comment")
        number = int(url[len(prefix):])
        updates.setdefault(number, {})[row["id"]] = row
    result = before.copy()
    for number, edits in updates.items():
        comments = {row["id"]: row for row in before.get(number, ())}
        comments.update(edits)
        result[number] = [comments[key] for key in sorted(comments)]
    return result
