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
    status: str | None = None
    agent: str | None = None


def _line(body, name):
    match = re.search(rf"^{name}:\s*(.+)$", body or "", re.MULTILINE | re.IGNORECASE)
    return match.group(1).strip().strip("`").strip() if match else None


def _branch(body):
    """Take the backticked name or the first word, so a line that goes on to `. PR into main.` reads as its branch."""
    match = re.match(r"`([^`]+)`|[^\s`]+", _line(body, "Branch") or "")
    return (match.group(1) or match.group()).strip() if match else None


def _tier_and_kind(body, tiers):
    """Take the first configured tier name on the Tier line, so `Tier: backend, hard` reads as hard."""
    line = _line(body, "Tier")
    words = re.findall(r"[\w-]+", (line or "").casefold())
    tier = next((word for word in words if word in tiers), words[0] if words else "normal")
    kind = (_line(body, "Kind") or ("ui" if "ui" in words else "backend")).casefold()
    return tier, kind


def read_ticket(row, tiers=()):
    """Return decide's Ticket and its TicketInfo for one tracking issue row; tiers are the configured names."""
    number = row["number"]
    card = row.get("card") or {}
    status = (card.get("status") or {}).get("name")
    milestone = (row.get("milestone") or {}).get("title")
    blockers = tuple(link["number"] for link in row.get("blocked_by") or [] if link.get("state") == "OPEN")
    pull = row.get("pull_request") or {}
    tier, kind = _tier_and_kind(row.get("body"), tiers)
    ticket = Ticket(
        issue=number, open=row.get("state") == "open", card=status, milestone=milestone,
        open_blockers=blockers, tier=tier, head=(pull.get("head") or {}).get("sha"),
        labels=frozenset(label["name"] for label in row.get("labels") or []),
        agent_state=(card.get("stage") or {}).get("name"),
        type=(row.get("type") or {}).get("name"),
        # shortcut: no ceiling files yet; read them here once tracking serves the project's size ceilings.
    )
    info = TicketInfo(number, row.get("title") or "", kind, _branch(row.get("body")) or f"task/{number}",
                      status, (card.get("agent") or {}).get("text"))
    return ticket, info
