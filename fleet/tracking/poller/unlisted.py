"""Open issues the repository list has not shown yet."""

from http.client import HTTPException
from threading import Lock

from .delta import RECONCILE
from .quota import BudgetReached, PollUnavailable

CHASE_LIMIT = 10
RETRY_AFTER = 60
LINKS = ("parent", "blocked_by", "sub_issues")


def referenced(rows, details, repository):
    wanted = set()
    for relations in details.values():
        for name in LINKS:
            links = relations.get(name) or ()
            for link in [links] if isinstance(links, dict) else links:
                same = ((link.get("repository") or {}).get("nameWithOwner") or "").casefold() == repository.casefold()
                if same and link.get("state") == "OPEN" and link.get("number") not in rows:
                    wanted.add(link["number"])
    return sorted(wanted)


def chosen(rows, wanted, found, retry, now):
    adopted = {number: row for number, row in found.items() if number not in rows}
    chase = [number for number in wanted if number not in adopted and retry.get(number, 0) <= now]
    return adopted, chase[:CHASE_LIMIT]


class Unlisted:
    def __init__(self):
        self._lock = Lock()
        self._found = {}
        self._retry = {}

    def found(self, row):
        if row.get("state") == "open":
            with self._lock:
                self._found[row["number"]] = row

    def rows(self, rows, wanted, read, now):
        with self._lock:
            found, self._found = self._found, {}
        self._retry = {number: at for number, at in self._retry.items() if at > now}
        adopted, chase = chosen(rows, wanted, found, self._retry, now)
        for number in chase:
            try:
                row = read(number)
            except BudgetReached:
                break
            except (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError):
                self._retry[number] = now + RETRY_AFTER
                continue
            if row is None or row.get("state") != "open":
                self._retry[number] = now + RECONCILE
            else:
                adopted[number] = row
        return adopted
