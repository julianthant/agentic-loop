"""Reads tickets from the tracking API and turns its issue rows into decide's tickets."""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fleet.config.machine import DEFAULT_TIERS
from fleet.loop.decide import Ticket

TIMEOUT = 5
LOOKUP_TIMEOUT = 30


class TrackingError(RuntimeError):
    """Tracking did not answer, or its sample was stale or empty."""


class TrackingClient:
    def __init__(self, url, token=None, opener=urlopen):
        self.url = url.rstrip("/")
        self.token = token
        self.opener = opener

    def issues(self, repo):
        return self._sample(repo, "issues", list)

    def issue(self, repo, number):
        return self._sample(repo, "issues", dict, number=number)

    def heads(self, repo):
        return self._sample(repo, "heads", dict)

    def pulls(self, repo):
        return self._sample(repo, "pulls", dict)

    def runs(self, repo):
        return self._sample(repo, "runs", dict)

    def task_workflow(self, repo):
        projects = self._send("GET", "projects", {})
        return next((row["task_ci_workflow"] for row in projects if row["repository"] == repo), None)

    def _sample(self, repo, name, kind, **query):
        sample = self._send("GET", name, {"repo": repo, **query})
        if sample.get("stale") or not isinstance(sample.get("data"), kind):
            raise TrackingError(f"tracking has no fresh {name} for {repo}")
        return sample["data"]

    def issues_by_prefix(self, repo, prefix):
        rows = self._send("GET", "issue-lookup", {"repo": repo, "prefix": prefix}, timeout=LOOKUP_TIMEOUT)
        if (not isinstance(rows, list)
                or any(not isinstance(row, dict) or not isinstance(row.get("title"), str)
                       or not row["title"].startswith(prefix) for row in rows)):
            raise TrackingError(f"tracking returned invalid issue matches for {repo}")
        return rows

    def write_card(self, repo, number, field, value):
        return self._send("POST", "cards", {"repo": repo, "number": number}, {"field": field, "value": value})

    def _send(self, method, route, query, body=None, *, timeout=TIMEOUT):
        request = Request(f"{self.url}/api/{route}?{urlencode(query)}", method=method,
                          data=None if body is None else json.dumps(body).encode())
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener(request, timeout=timeout) as reply:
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
    return (match.group(1) or match.group().rstrip(".,;:")).strip() if match else None


# Tier lines written before Fleet named its tiers give an area, then a difficulty: `backend, not multi-step`.
LEGACY_TIERS = {"hard": "hard", "not multi-step": "normal", "easy": "normal", "simple": "normal",
                "backend": "normal", "ui": "normal", "docs": "normal"}


def _tier_and_kind(body, tiers):
    """Read the Tier line as a configured tier, the last part first; a line that names none stays as written."""
    line = (_line(body, "Tier") or "normal").casefold()
    parts = [part.strip() for part in line.split(",")]
    names = [name for part in reversed(parts) for name in (part, LEGACY_TIERS.get(part))]
    tier = next((name for name in names if name in tiers), line)
    return tier, ticket_kind(body)


def ticket_kind(body):
    """The Kind line, else the area a legacy Tier line opens with: `UI, simple` is ui and `docs` is docs."""
    area = re.match(r"ui|docs", (_line(body, "Tier") or "").casefold())
    return (_line(body, "Kind") or (area.group() if area else "backend")).casefold()


def unknown_tier(tier, tiers):
    """Why a ticket on tier cannot start, or None when the tier is configured and takes a coder."""
    if tier == "top":
        return "the top tier only advises: no coder starts on it"
    return None if tier in tiers else f"unknown tier {tier!r}; the tiers are {', '.join(tiers)}"


def read_ticket(row, tiers=tuple(DEFAULT_TIERS)):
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
