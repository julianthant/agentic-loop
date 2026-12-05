"""Reads tickets from the tracking API and turns its issue rows into decide's tickets."""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fleet.loop.decide import Ticket

TIMEOUT = 5


class TrackingError(RuntimeError):
    """Tracking did not answer, or its sample was stale or empty."""


class TrackingClient:
    def __init__(self, url, token=None, opener=urlopen):
        self.url = url.rstrip("/")
        self.token = token
        self.opener = opener

    def issues(self, repo):
        sample = self._send("GET", "issues", {"repo": repo})
        if sample.get("stale") or not isinstance(sample.get("data"), list):
            raise TrackingError(f"tracking has no fresh issues for {repo}")
        return sample["data"]

    def write_card(self, repo, number, field, value):
        return self._send("POST", "cards", {"repo": repo, "number": number}, {"field": field, "value": value})

    def _send(self, method, route, query, body=None):
        request = Request(f"{self.url}/api/{route}?{urlencode(query)}", method=method,
                          data=None if body is None else json.dumps(body).encode())
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener(request, timeout=TIMEOUT) as reply:
                return json.loads(reply.read())
        except (OSError, ValueError) as error:
            raise TrackingError(f"tracking {method} {route}: {error}") from error


@dataclass(frozen=True)
class TicketInfo:
    """What the loop needs beyond decide's ticket to start one."""

    issue: int
    title: str
    kind: str
    branch: str


def _line(body, name):
    match = re.search(rf"^{name}:\s*(.+)$", body or "", re.MULTILINE | re.IGNORECASE)
    return match.group(1).strip().strip("`").strip() if match else None


def read_ticket(row):
    """Return decide's Ticket and its TicketInfo for one tracking issue row."""
    number = row["number"]
    card = row.get("card") or {}
    status = (card.get("status") or {}).get("name")
    milestone = (row.get("milestone") or {}).get("title")
    blockers = tuple(link["number"] for link in row.get("blocked_by") or [] if link.get("state") == "OPEN")
    pull = row.get("pull_request") or {}
    tier = (_line(row.get("body"), "Tier") or "normal").split(",")[0].strip().casefold()
    ticket = Ticket(
        issue=number, open=row.get("state") == "open", card=status, milestone=milestone,
        open_blockers=blockers, tier=tier, head=(pull.get("head") or {}).get("sha"),
        # shortcut: no ceiling files yet; read them here once tracking serves the project's size ceilings.
    )
    info = TicketInfo(number, row.get("title") or "", (_line(row.get("body"), "Kind") or "backend").casefold(),
                      _line(row.get("body"), "Branch") or f"task/{number}")
    return ticket, info
