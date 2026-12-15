import re
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock, local
from time import time

from fleet.config.machine import WSL_HOST
from fleet.github.cards import CARD_FIELDS, CardFieldError
from fleet.loop.mail import overdue_question
from fleet.loop.mail.registration import NO_ORCHESTRATOR, registration
from fleet.loop.run._dependency_wait import PROSE_REF, blockers
from fleet.store import DecisionsStore, StoreError, coder_sessions, open_project
from fleet.store.accounts import AccountsStore, AccountsStoreError
from fleet.store.events import PAGE_LIMIT, ProjectEvents
from fleet.store.seats import serve as serve_projects
from fleet.tracking.poller import INTERVAL, SNAPSHOT_NAME, Poller, issue_deadline, with_oldest

from .batch import batch_of, labelled_later
from .cards import Cards
from .events import Events

ROUND_FIELDS = ("state", "ci_rounds", "fix_rounds", "blocked")
PERSON_WAIT = re.compile(
    r"\s*Waiting on:\s*(?:operator|orchestrator|approval|approved?|approves|ruling|permission|"
    r"please\s+decide|decide\s+(?:whether|if|which|how|what|when|who|where|between|on))\b",
    re.IGNORECASE,
)


def wait_fields(row):
    refs = blockers(row)
    reason = PROSE_REF.sub(" ", (row.blocked or "").replace("`", " "))
    return {"waits_on": [{"repository": repository, "number": number} for repository, number in sorted(refs)],
            "needs_person": bool(PERSON_WAIT.match(reason))}


def question_text(decision, now):
    if decision is None:
        return None
    overdue = overdue_question(decision, now)
    return f"{overdue}. {decision.body}" if overdue else decision.body


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Project:
    database: Path
    board: int | None = None
    base_branch: str | None = None
    task_ci_workflow: str | None = None
    release_workflow: str | list[str] | None = None
    staging_branch: str | None = None
    production_branch: str | None = None
    pr_ci_workflow: str | None = None
    allow_ci_rerun: bool = True
    hosts: tuple[str, ...] = ()

    def describe(self):
        return {key: value for key, value in vars(self).items() if key != "database"}


class Tracking:
    def __init__(self, projects, poller, *, card_writer=None, accounts_database=None):
        self.projects = dict(projects)
        self.poller = poller
        self.events, self.cards = Events(), Cards()
        self.lease_locks, self.metadata_locks = {repo: Lock() for repo in self.projects}, {}
        self._check_locks = {kind: Lock() for kind in ("loop",)}
        self.card_writer, self._card_mutation, self._card_mutation_lock = card_writer, local(), Lock()
        self.accounts = AccountsStore(accounts_database) if accounts_database is not None else None
        self.decisions = DecisionsStore(accounts_database) if accounts_database is not None else None
        self.event_logs = {repo: ProjectEvents(project.database, repo) for repo, project in self.projects.items()}
        self.event_marks, self.events_pruned_at = {}, {}
        for repo in self.event_logs:
            try:
                self.event_marks[repo] = self.event_logs[repo].last_id()
            except StoreError:
                continue
        if isinstance(poller, Poller):
            poller.keep_snapshots({repo: project.database.with_name(SNAPSHOT_NAME) for repo, project in self.projects.items()})

    def register_projects(self):
        if self.accounts is not None:
            for project in self.projects.values():
                if not project.database.is_file():
                    with open_project(project.database):
                        pass
            self.accounts.reservations(serve_projects, [project.database for project in self.projects.values()])

    def project(self, repo):
        if repo not in self.projects:
            raise APIError(404, "Unknown project")
        return self.projects[repo]

    def leases(self, repo):
        with open_project(self.project(repo).database) as store:
            return [asdict(lease) for lease in store.list_leases()]

    def rounds(self, repo):
        with open_project(self.project(repo).database) as store:
            aliases = store.seat_aliases()
            asking = {aliases[dispatch][0] for dispatch in store.waiting_dispatches() if dispatch in aliases}
            return {number: {field: getattr(row, field) for field in ROUND_FIELDS}
                    | {"asking": number in asking, "hold": (store.hold(number) or {}).get("kind")} | wait_fields(row)
                    for number, row in store.ticket_rounds(repo).items()}

    def waiting(self, repo):
        try:
            mail = {} if self.decisions is None else {row.message_id: row for row in self.decisions.list_decisions()}
        except AccountsStoreError:
            mail = {}
        with open_project(self.project(repo).database) as store:
            held = store.question_holds()
            asked = {}
            for lease in store.list_leases():
                asked.setdefault(lease.issue, set()).update(store.question_ids(lease)[1])
        waiting, now = {}, time()
        for number in held.keys() | asked.keys():
            questions = [{"id": question, "text": question_text(mail.get(question), now)}
                         for question in sorted(asked.get(number, ()))
                         if question not in mail or mail[question].answer is None]
            if questions or number in held:
                waiting[number] = {"questions": questions, "question_hold": number in held}
        return waiting

    def issue(self, repo, number, *, comments=True, fresh=False, caller="issues", deadline=None):
        self.project(repo)
        deadline = deadline or issue_deadline()
        sources, observation, pending = self.poller.issue_snapshot(repo, number)
        sample = sources["issues"]
        row = (sample["data"] or {}).get(number)
        details = (sources["issue_details"]["data"] or {}).get(number)
        tracked = row is not None
        flights = self.poller.issue_flights
        use_poll = tracked and details is not None and not pending and (not sample["stale"] or sample.get("restored"))
        if fresh:
            started = (details or {}).get("detail_poll_start")
            use_poll = (use_poll and caller == "loop" and not sample["error"] and sample["age_seconds"] < INTERVAL
                        and started is not None and 0 <= flights.clock() - started < INTERVAL)
        discussion_sample = sources.get("comments")
        cached = comments and not fresh and discussion_sample and (
            not discussion_sample["stale"] or discussion_sample.get("restored") or sample.get("restored"))
        fetch_comments = comments and not fresh and not cached
        if not use_poll:
            def fetch():
                issue = self.poller.issue(repo, number, caller=caller)
                if issue is not None:
                    return (*issue, self.poller.comments(repo, number) if fetch_comments else None)

            key = (repo, number, "fresh" if fresh else fetch_comments, observation, pending)
            sample = flights.read(key, fetch, fresh=caller == "custody", bounded=fresh, deadline=deadline)
            if sample["data"] is None:
                raise APIError(404, "Unknown issue")
            row, details, discussion = sample["data"]
        if cached:
            discussion, sample = discussion_sample["data"], with_oldest(sample, discussion_sample)
        elif comments and (use_poll or fresh):
            discussion = flights.read(
                (repo, number, "comments", observation), lambda: self.poller.comments(repo, number),
                fresh=fresh, deadline=deadline)["data"]
        leases = [lease for lease in self.leases(repo) if lease["issue"] == number]
        data = self.issue_row(repo, number, row, details, leases, sources["pulls"]["data"] or {},
                              round_state=self.rounds(repo).get(number), waiting=self.waiting(repo).get(number),
                              tracked=tracked)
        with open_project(self.project(repo).database) as store:
            data["coder_sessions"] = coder_sessions(store, number)
        if comments:
            data["comments"] = discussion
        return sample | {"data": data}

    def lookup_issue(self, repo, field, value):
        self.project(repo)
        rows = self.poller.lookup_issue(repo, field, value)
        if field == "prefix":
            return rows
        if not rows:
            raise APIError(404, "Unknown issue")
        if len(rows) != 1:
            raise APIError(409, "Multiple issues have that exact title")
        return rows[0]

    def issue_row(self, repo, number, row, details, leases, pulls, *, round_state=None, waiting=None, tracked=True):
        cards = [card for card in details.get("cards", []) if not card.get("isArchived")]
        refs = details.get("pull_requests", [])
        pull = next((ref for ref in refs if ref["state"] == "OPEN"), refs[0] if refs else None)
        if pull and pull["repository"]["nameWithOwner"].casefold() == repo.casefold():
            cached = pulls.get(pull["number"], pull)
            if pull["state"] == "MERGED" and not cached.get("merged_at"):
                cached = cached | {"state": "MERGED"}
            pull = cached
        revision = details.get("card_revision", 0)
        card = self.cards.read(repo, number, cards[0] if cards else None, revision, tracked=tracked)
        public_details = {key: value for key, value in details.items()
                          if key not in {"card_revision", "cards", "detail_poll_start"}}
        return row | public_details | {"card": card, "leases": leases, "pull_request": pull,
                                       "round": round_state, "waiting": waiting}

    def _write_card_field(self, card_id, field, value):
        writer = self.card_writer
        mutate = getattr(writer, "_mutate", None)
        self._card_mutation.attempted = mutate is None
        if mutate is not None:
            with self._card_mutation_lock:
                if not getattr(writer, "_mutation_tracked", False):
                    def tracked(*args, **kwargs):
                        self._card_mutation.attempted = True
                        return mutate(*args, **kwargs)
                    writer._mutate, writer._mutation_tracked = tracked, True
        return writer(card_id, field, value)

    def write_card(self, repo, number, field, value, *, before=None, after=None):
        if self.card_writer is None:
            raise APIError(503, "Card writer unavailable")
        with self.cards.lock_for(repo, number):
            card = self.issue(repo, number, comments=False, caller="card")["data"]["card"]
            if card is None:
                raise APIError(404, "Issue has no active project card")
            undo = before(card) if before is not None else None
            try:
                written = self._write_card_field(card["id"], field, value)
            except CardFieldError as error:
                if undo is not None:
                    undo()
                raise APIError(400, str(error)) from error
            except Exception:
                if undo is not None and not self._card_mutation.attempted:
                    undo()
                raise
            if after is not None:
                after()
            value = written if isinstance(written, str) else value
            projected = None if value is None else {CARD_FIELDS[field][1]: value}
            self.poller.issue_flights.invalidate(repo, number)
            tracked = number in (self.poller.snapshot(repo)["issues"]["data"] or {})
            if tracked:
                revision = self.poller.invalidate_card(repo, number)
                card = self.cards.publish(repo, number, card, field, projected, revision)
            else:
                card = card | {field: projected}
            self.events.publish("card", {"repository": repo, "number": number, "data": card}, immediate=True)
            return card

    def read(self, route, repo, number):
        if route == "projects":
            return [{"repository": name} | project.describe() for name, project in self.projects.items()]
        if route in {"accounts", "loop"}:
            return self.check_state(route)
        if route == "test-slots":
            return self.test_slots()
        if route == "status":
            return self.status()
        if route == "decisions":
            return self.decision_list()
        if route == "leases":
            return (self.leases(repo) if number is None else
                    self.issue(repo, number, comments=False, caller="leases")["data"]["leases"])
        self.project(repo)
        if route == "jobs":
            return self.poller.jobs(repo, number)
        if route == "job-errors":
            return self.poller.job_errors(repo, number)
        if route == "issues":
            if number is not None:
                return self.issue(repo, number)
            return self.issue_list(repo, self.leases(repo), *self.poller.list_snapshot(repo))
        return self.poller.snapshot(repo)[route]

    def issue_list(self, repo, rows, sources, comments):
        sample = sources["issues"]
        if sample["data"] is None:
            return sample
        details = sources["issue_details"]["data"] or {}
        pulls = sources["pulls"]["data"] or {}
        leases = {}
        for lease in rows:
            leases.setdefault(lease["issue"], []).append(lease)
        rounds, waiting = self.rounds(repo), self.waiting(repo)
        return sample | {"data": [
            self.issue_row(repo, number, row, details.get(number, {}), leases.get(number, []), pulls,
                           round_state=rounds.get(number), waiting=waiting.get(number))
            | {"batch": batch_of(row, comments(number)) if labelled_later(row) else None}
            for number, row in sample["data"].items()
        ]}

    def test_slots(self):
        return {"capacity": 0, "holders": []}

    def check_state(self, kind):
        if kind == "accounts":
            if self.accounts is None:
                return {"last_checked_at": None, "usage": []}
            usage = [asdict(row) for row in self.accounts.list_accounts() if row.key.host != WSL_HOST]
            for row in usage:
                del row["standalone_routes"]
            return {"last_checked_at": self.accounts.last_checked_at(), "usage": usage}
        state = (self.accounts.check_state(kind) if self.accounts is not None
                 else {"request_id": 0, "pending": False, "result": None})
        if kind == "loop":
            registered = self.accounts is not None and registration(self.accounts).get("terminal")
            state["orchestrator_status"] = "registered" if registered else NO_ORCHESTRATOR
        return state

    def publish_events(self, now=None):
        now = time() if now is None else now
        for repo, log in self.event_logs.items():
            try:
                self._publish_events(repo, log, now)
            except StoreError:
                continue

    def _publish_events(self, repo, log, now):
        if repo not in self.event_marks:
            self.event_marks[repo] = log.last_id()
            self.events.publish("reset", {})
        while batch := log.page(self.event_marks[repo], PAGE_LIMIT):
            for event in batch:
                self.events.publish("event", {"repository": repo, "data": event})
            self.event_marks[repo] = batch[-1]["id"]
        if now - self.events_pruned_at.get(repo, now - 3600) >= 3600:
            log.prune(now)
            self.events_pruned_at[repo] = now

    def event_page(self, repo, since, limit):
        self.project(repo)
        if limit is None:
            limit = 100
        if not 0 < limit <= PAGE_LIMIT:
            raise APIError(400, f"Expected a limit from 1 to {PAGE_LIMIT}")
        return self.event_logs[repo].page(since, limit)

    def decision_list(self):
        if self.decisions is None:
            return []
        now = time()
        listed = []
        for decision in self.decisions.list_decisions():
            item = asdict(decision)
            if overdue := overdue_question(decision, now):
                item["subject"] = f"{overdue}. {decision.subject}"
            listed.append(item)
        return listed

    def write_check(self, kind, result=None):
        if self.accounts is None:
            raise APIError(503, "Check store unavailable")
        with self._check_locks[kind]:
            try:
                state = (self.accounts.request_check(kind) if result is None
                         else self.accounts.record_check(kind, result))
            except ValueError as error:
                raise APIError(409, str(error)) from error
            self.events.publish(f"{kind}_check", {"repository": None, "data": state}, immediate=True)
            return state

    def event_sources(self):
        snapshots = {}
        for repo in self.projects:
            snapshots[repo], comments = self.poller.list_snapshot(repo)
            for name in ("milestones", "pulls", "runs", "heads"):
                yield (name, repo), snapshots[repo][name]["data"]
            try:
                leases = self.leases(repo)
            except StoreError:
                yield ("project_health", repo), {"error": "Tracking store unavailable"}
                continue
            yield ("project_health", repo), {"error": None}
            yield ("leases", repo), [stable_lease(lease) for lease in leases]
            issues = self.issue_list(repo, leases, snapshots[repo], comments)["data"]
            yield ("issues", repo), None if issues is None else [
                row | {"leases": [stable_lease(lease) for lease in row["leases"]]} for row in issues
            ]
        try:
            for kind in ("loop", "accounts"):
                yield (kind, None), self.check_state(kind)
            yield ("decisions", None), self.decision_list()
        except AccountsStoreError:
            yield ("checks_health", None), {"error": "Check store unavailable"}
        else:
            yield ("checks_health", None), {"error": None}
        yield ("test-slots", None), self.test_slots()
        yield ("status", None), self.status(include_age=False, snapshots=snapshots)

    def status(self, *, include_age=True, snapshots=None):
        if snapshots is None:
            snapshots = {repo: self.poller.sources(repo) for repo in self.projects}
        excluded = {"data"} if include_age else {"data", "age_seconds"}
        return self.poller.status() | {"sources": {
            repo: {name: {key: value for key, value in sample.items() if key not in excluded}
                   for name, sample in sources.items()}
            for repo, sources in snapshots.items()
        }}


def stable_lease(lease):
    return {key: value for key, value in lease.items() if key != "age_seconds"}
