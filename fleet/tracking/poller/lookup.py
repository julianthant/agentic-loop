"""Short-lived, per-repository cache for issue state reads."""

from collections import OrderedDict
from threading import Lock

from .quota import PollUnavailable


def issue_summary(row):
    if (type(row.get("number")) is not int or not isinstance(row.get("title"), str)
            or row.get("state") not in ("open", "closed")):
        raise PollUnavailable("GitHub REST returned invalid issue state")
    return {key: row.get(key) for key in ("number", "title", "state", "closed_at")}


class IssueLookup:
    def __init__(self, reads, clock, lifetime):
        self.reads = reads
        self.clock = clock
        self.lifetime = lifetime
        self.lock = Lock()
        self.history = {}
        self.history_at = None
        self.numbered = OrderedDict()

    def find(self, field, value):
        with self.lock:
            now = self.clock()
            fresh = self.history_at is not None and now - self.history_at < self.lifetime
            if field == "number":
                if fresh and value in self.history:
                    return [self.history[value]]
                return self._by_number(value, now)
            if not fresh:
                # Read repository pages so a title match is independent of the search index.
                rows = (issue_summary(row) for row in self.reads.issue_history() if "pull_request" not in row)
                self.history = {row["number"]: row for row in rows}
                self.history_at = self.clock()
            if field == "title":
                return [row for row in self.history.values() if row["title"] == value]
            return [row for row in self.history.values() if row["title"].startswith(value)]

    def _by_number(self, number, now):
        cached = self.numbered.get(number)
        if cached is None or now - cached[0] >= self.lifetime:
            row = self.reads.issue(number)
            cached = (self.clock(), [issue_summary(row)] if row is not None else [])
            self.numbered[number] = cached
        self.numbered.move_to_end(number)
        if len(self.numbered) > 128:
            self.numbered.popitem(last=False)
        return cached[1]
