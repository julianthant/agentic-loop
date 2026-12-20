import json
import re
from dataclasses import dataclass, replace
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fleet.config.machine import DEFAULT_TIERS
from fleet.execution import digest
from fleet.github.client import GitHub
from fleet.github.labels import update_labels
from fleet.github.tickets import branch_name, tier_kind_lines
from fleet.loop.decide import HOLD_LABELS, HOLD_STATE, TICKET_TYPES, Ticket, release_reason
from fleet.loop.issue import decision_issue
from fleet.loop.run.followups import linked_pulls
from fleet.loop.run.jobs import CARD_RETRY
from fleet.ticket_plan import card_status, identity, local, managed, plan_tickets

TIMEOUT = 5
LOOKUP_TIMEOUT = 30
SAMPLE_RETRY_WAIT = 1
TRANSPORT_RETRY_WAIT = 1


class TrackingError(RuntimeError):
    pass


def failed_run_jobs(tracking, repo, sha, run_id):
    seen, cursor = {None}, None
    while True:
        report = tracking.ci_errors(repo, sha, cursor)
        yield from (job for job in report["jobs"] if job["run_id"] == run_id)
        cursor = report.get("next")
        if cursor is None:
            return
        if cursor in seen:
            raise TrackingError("CI errors pagination did not advance")
        seen.add(cursor)


class TrackingClient:
    def __init__(self, url, token=None, opener=urlopen):
        self.url = url.rstrip("/")
        self.token = token
        self.opener = opener
        self._label_writes = {}
        self.active_status = {}

    def issues(self, repo):
        return self._sample(repo, "issues", list)

    def issue(self, repo, number):
        return self._sample(repo, "issues", dict, number=number)

    def fresh_issue(self, repo, number):
        return self._sample(repo, "issues", dict, number=number, fresh=1)

    def start_issue(self, repo, number):
        return self._sample(repo, "issues", dict, number=number, fresh=1, allow_poll=False)

    def fresh_comments(self, repo, number):
        return self._sample(repo, "issues", list, number=number, comments=1)

    def milestones(self, repo):
        return self._sample(repo, "milestones", dict)

    def project_board(self, repo):
        projects = self._send("GET", "projects", {})
        return next((row["board"] for row in projects if row["repository"] == repo), None)

    def heads(self, repo):
        return self._sample(repo, "heads", dict)

    def pulls(self, repo):
        return self._sample(repo, "pulls", dict)

    def runs(self, repo):
        return self._sample(repo, "runs", dict)

    def polled_runs(self, repo):
        sample = self._send("GET", "runs", {"repo": repo})
        if not _fresh(sample, dict) or sample.get("error"):
            raise TrackingError(_refusal("runs", repo, sample))
        return sample["data"]

    def commit_runs(self, repo, sha):
        sample = self._send("GET", "runs", {"repo": repo, "sha": sha}, timeout=15)
        if sample.get("error") or sample.get("stale") or not isinstance(sample.get("data"), dict):
            raise TrackingError(f"tracking has no fresh runs for {repo}@{sha}")
        return sample["data"]

    def fresh_runs(self, repo, sha):
        sample = self._send("GET", "runs", {"repo": repo, "sha": sha, "fresh": 1}, timeout=15)
        if sample.get("error") or sample.get("stale") or not isinstance(sample.get("data"), dict):
            raise TrackingError(f"tracking has no fresh runs for {repo}@{sha}")
        return sample["data"]

    def dispatch_workflow(self, repo, name):
        sample = self._send("GET", "workflow", {"repo": repo, "name": name}, timeout=20)
        if sample.get("error") or not isinstance(sample.get("data"), dict):
            raise TrackingError(f"tracking has no fresh workflow {name} for {repo}")
        return sample["data"]

    def ci_errors(self, repo, sha, cursor=None):
        query = {"repo": repo, "sha": sha}
        if cursor:
            query["cursor"] = cursor
        return self._send("GET", "ci-errors", query, timeout=45)

    def jobs(self, repo, run_id):
        sample = self._send("GET", "jobs", {"repo": repo, "number": run_id}, timeout=15)
        if sample.get("error") or sample.get("stale") or not isinstance(sample.get("data"), list):
            raise TrackingError(f"tracking has no fresh jobs for {repo} run {run_id}")
        return sample["data"]

    def task_workflow(self, repo):
        projects = self._send("GET", "projects", {})
        return next((row["task_ci_workflow"] for row in projects if row["repository"] == repo), None)

    def _sample(self, repo, name, kind, *, allow_poll=True, **query):
        sample = self._send("GET", name, {"repo": repo, **query}, allow_poll=allow_poll)
        if not _fresh(sample, kind):
            sleep(SAMPLE_RETRY_WAIT)
            sample = self._send("GET", name, {"repo": repo, **query}, allow_poll=allow_poll)
        if not _fresh(sample, kind):
            raise TrackingError(_refusal(name, repo, sample))
        if name == "issues" and kind is list:
            self._apply_label_writes(repo, sample)
        return sample["data"]

    def _apply_label_writes(self, repo, sample):
        revision = sample.get("last_good_at")
        previous, writes = self._label_writes.get(repo, (None, {}))
        if revision is None:
            self._label_writes.pop(repo, None)
        elif previous is None:
            self._label_writes[repo] = revision, writes
        elif previous != revision:
            self._label_writes[repo] = revision, {}
            return
        if not writes:
            return
        for row in sample["data"]:
            if change := writes.get(row["number"]):
                added, removed = change
                labels = [label for label in row.get("labels") or [] if label["name"] not in removed]
                missing = added - {label["name"] for label in labels}
                row["labels"] = labels + [{"name": name} for name in sorted(missing)]

    def issues_by_prefix(self, repo, prefix):
        rows = self._send("GET", "issue-lookup", {"repo": repo, "prefix": prefix}, timeout=LOOKUP_TIMEOUT)
        if (not isinstance(rows, list)
                or any(not isinstance(row, dict) or not isinstance(row.get("title"), str)
                       or not row["title"].startswith(prefix) for row in rows)):
            raise TrackingError(f"tracking returned invalid issue matches for {repo}")
        return rows

    def write_labels(self, repo, number, add, remove):
        _, writes = self._label_writes.setdefault(repo, (None, {}))
        confirmed = update_labels(GitHub(), repo, number, add, remove)
        added, removed = writes.get(number, (set(), set()))
        writes[number] = (added - remove) | add, (removed - add) | remove
        return confirmed

    def write_card(self, repo, number, field, value):
        hold = field == "stage" and isinstance(value, str) and value.casefold() == HOLD_STATE.casefold()
        card = self._send("POST", "cards", {"repo": repo, "number": number}, {"field": field, "value": value},
                          retry_write=not hold)
        if field == "status" and value == "Active":
            self.active_status[repo] = (card.get("status") or {}).get("name")
        return card

    def _send(self, method, route, query, body=None, *, timeout=TIMEOUT, retry_write=False, allow_poll=True):
        request = Request(f"{self.url}/api/{route}?{urlencode(query)}", method=method,
                          data=None if body is None else json.dumps(body).encode())
        if route == "cards" or route == "issues" and query.get("fresh") and allow_poll:
            request.add_header("X-Fleet-Caller", "loop")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        if route == "cards" and CARD_RETRY.get():
            request.add_header("X-Fleet-Retry", "1")
        for can_retry in (method == "GET" or retry_write, False):
            try:
                with self.opener(request, timeout=timeout) as reply:
                    return json.loads(reply.read())
            except (OSError, ValueError) as error:
                if route == "cards" and isinstance(error, HTTPError) and error.code == 400:
                    try:
                        message = json.load(error)["error"]
                    except (OSError, ValueError, TypeError, KeyError):
                        message = str(error)
                    raise TrackingError(f"tracking POST cards: {message}") from error
                if not can_retry or not _transient(error):
                    raise TrackingError(f"tracking {method} {route}: {error}") from error
                if route == "cards":
                    request.add_header("X-Fleet-Retry", "1")
                sleep(TRANSPORT_RETRY_WAIT)


def _transient(error):
    if isinstance(error, HTTPError):
        return 500 <= error.code < 600 and "polling budget reached" not in str(error)
    if isinstance(error, URLError):
        error = error.reason
    return isinstance(error, TimeoutError)


def _fresh(sample, kind):
    return isinstance(sample, dict) and not sample.get("stale") and isinstance(sample.get("data"), kind)


def _refusal(name, repo, sample):
    stale = sample.get("stale") if isinstance(sample, dict) else None
    error = sample.get("error") if isinstance(sample, dict) else None
    return f"tracking has no fresh {name} for {repo}; stale {stale}; error {error}"


@dataclass(frozen=True)
class TicketInfo:

    issue: int
    title: str
    kind: str
    branch: str
    status: str | None = None
    agent: str | None = None
    gate: str | None = None
    comments: tuple = ()
    body: str = ""
    pulls: tuple = ()
    plan: dict | None = None
    selection_key: str | None = None
    resume_head: str | None = None
    resume_pull: int | None = None

    def checkout(self, default):
        if self.resume_head:
            return {"base": f"origin/{self.branch}", "pr": self.resume_pull}
        return {"base": default, "pr": None}


def _line(body, name):
    match = re.search(rf"^{name}:[ \t]*(.+)$", body or "", re.MULTILINE | re.IGNORECASE)
    return match.group(1).strip().strip("`").strip() if match else None


def _branch(body):
    return branch_name(_line(body, "Branch"))


def _tier_and_kind(body, tiers):
    found, unread = tier_kind_lines(body)
    unread += [f"{label}: {values[1]}" for label, values in found.items() if len(values) > 1]
    unread += [f"Kind: {kind}" for kind in found["Kind"] if kind not in ("backend", "ui")]
    return (unread or found["Tier"] or ["normal"])[0], ticket_kind(body)


def ticket_kind(body):
    found, _ = tier_kind_lines(body)
    area = re.match(r"ui|docs", (found["Tier"] or [""])[0].casefold())
    return (found["Kind"] or [area.group() if area else "backend"])[0]


def unknown_tier(tier, tiers):
    if tier == "top":
        return "the top tier only advises: no coder starts on it"
    return None if tier in tiers else f"unknown tier {tier!r}; the tiers are {', '.join(tiers)}"


def read_ticket(row, tiers=tuple(DEFAULT_TIERS)):
    number = row["number"]
    plan = row.get("assignment") or row.get("planned")
    problem = row.get("start_problem")
    if plan and plan["issues"][0] != number:
        problem = f"Already assigned to #{plan['issues'][0]}."
        plan = None
    card = row.get("card") or {}
    status = card_status(row)
    milestone = (row.get("milestone") or {}).get("title")
    links = [link for link in row.get("blocked_by") or []
             if link.get("state") == "OPEN" or row.get("blocked_by_stale")]
    pull = row.get("pull_request") or {}
    tier, kind = _tier_and_kind(row.get("body"), tiers)
    ticket = Ticket(
        issue=number, open=row.get("state") == "open", card=status, start_problem=problem,
        milestone=milestone or (str(plan["milestone"]) if plan else None),
        open_blockers=tuple(link["number"] for link in links), tier=tier, head=(pull.get("head") or {}).get("sha"),
        labels=frozenset(label["name"] for label in row.get("labels") or []),
        agent_state=(card.get("stage") or {}).get("name"),
        type=(row.get("type") or {}).get("name"),
        queue_rank=(row.get("fleet_ticket") or {}).get("rank"),
        blocker_refs=tuple(((link.get("repository") or {}).get("nameWithOwner"), link["number"]) for link in links),
    )
    gate = _line(row.get("body"), "Gate") or "none"
    branch = plan["branch"] if plan else _branch(row.get("body")) or f"task/{number}"
    proposal = row.get("fleet_ticket") or {}
    selection_key = digest(identity(proposal)) if not plan and proposal.get("selected") else None
    info = TicketInfo(number, row.get("title") or "", kind, branch,
                      status, (card.get("agent") or {}).get("text"), None if gate.casefold() == "none" else gate,
                      issue_comments(row), row.get("body") or "", linked_pulls(row), plan, selection_key,
                      proposal.get("resume_head") if selection_key else None,
                      pull.get("number") if selection_key and proposal.get("resume_head") else None)
    return ticket, info


def issue_comments(row):
    comments = row.get("comments")
    return tuple(comments) if isinstance(comments, list) else ()


def verify_selection(tracking, project, row, info):
    repo = project.repository
    rows = [row]
    parent = row.get("parent")
    if parent and local(repo, parent):
        rows.append(tracking.start_issue(repo, parent["number"]))
    tickets = [t for t in plan_tickets(repo, rows) if t["issues"] == [row["number"]]]
    if len(tickets) != 1 or tickets[0]["status"] != "ready" or (row.get("type") or {}).get("name") not in TICKET_TYPES:
        raise TrackingError("The selected ticket is no longer ready")
    current = identity(tickets[0]) | {"branch": _branch(row.get("body"))}
    if digest(current) != info.selection_key or tickets[0].get("resume_head") != info.resume_head:
        raise TrackingError("The selected ticket changed before dispatch")
    if info.resume_head:
        pull = row["pull_request"]
        if (pull["base"]["ref"] != project.base_branch or pull["head"]["ref"] != info.branch
                or tracking.heads(repo).get(info.branch) != info.resume_head
                or not any(ref["state"] == "OPEN" and ref["number"] == pull["number"] for ref in info.pulls)):
            raise TrackingError("The draft pull request no longer matches the selected ticket")


def fresh_coder_info(tracking, project, info, *, starting=False):
    row = decision_issue(tracking, project.repository, info.issue, allow_poll=not starting)
    if info.plan:
        from fleet.loop.run.ticket_groups import verify_group
        verify_group(tracking, project.repository, row, info.plan, starting=starting)
    elif starting:
        if row.get("assignment") or managed(row):
            raise TrackingError("Refresh the ticket plan before starting this issue")
        if info.selection_key:
            verify_selection(tracking, project, row, info)
    if any(label["name"] in HOLD_LABELS for label in row.get("labels") or ()):
        raise TrackingError("ticket is held")
    if starting:
        links = row.get("blocked_by")
        if not isinstance(links, list) or row.get("blocked_by_stale"):
            raise TrackingError("tracking has no fresh blocked-by links")
        if open_blockers := [f"#{link['number']}" for link in links if link.get("state") == "OPEN"]:
            raise TrackingError("ticket is blocked by " + ", ".join(open_blockers))
    return replace(info, comments=issue_comments(row), body=row.get("body") or "", pulls=linked_pulls(row))


def release_reason_now(tracking, repo, number, tiers):
    return release_reason(read_ticket(decision_issue(tracking, repo, number), tiers)[0])
