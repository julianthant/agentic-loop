"""Per-project scheduling and snapshots for GitHub reads."""

from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, replace
from http.client import HTTPException
from itertools import count
from threading import TIMEOUT_MAX, Lock, Thread
from time import time

from .cards import CardScan
from .deadline import UNBOUNDED, DeadlineReached
from .details import CARD_FIELD, IssueDetails
from .lookup import IssueLookup, issue_summary
from .quota import PollUnavailable, Quota
from .rest import RepositoryReads
from .transport import GitHubTransport, Response

__all__ = ["GitHubTransport", "Poller", "Response"]

INTERVAL = 3
SLOW_INTERVAL = 12
CARD_SCAN_INTERVAL = 30
STALE_AFTER = 30
READ_ORDER = count(1)
SOURCES = ("issues", "pulls", "heads", "runs", "milestones")
READ_ERRORS = (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError)


def read_error(error):
    if isinstance(error, (PollUnavailable, TimeoutError)):
        return str(error) or type(error).__name__
    return type(error).__name__


@dataclass(frozen=True)
class Sample:
    data: object = None
    last_good_at: float | None = None
    error: str | None = None
    order: int = 0

    def snapshot(self, now):
        age = None if self.last_good_at is None else max(0, now - self.last_good_at)
        return {
            "data": deepcopy(self.data),
            "last_good_at": self.last_good_at,
            "age_seconds": age,
            "stale": age is None or age >= STALE_AFTER,
            "error": self.error,
        }


class IssueCache:
    def __init__(self, clock):
        self.clock = clock
        self.lock = Lock()
        self.samples = OrderedDict()
        self.pending = {}

    def invalidate(self, repo, number):
        with self.lock:
            self.samples.pop((repo, number), None)
            self.pending.pop((repo, number), None)

    def read(self, key, fetch, *, fresh, polled=None, minimum=0):
        with self.lock:
            now = self.clock()
            if not fresh:
                sample = self.samples.get(key)
                if sample and sample.order >= minimum and now - sample.last_good_at < STALE_AFTER:
                    self.samples.move_to_end(key)
                    return sample.snapshot(now)
                if polled:
                    return polled
            flights = self.pending.setdefault(key, [])
            pending = None if fresh else next(
                (read for read, forced, order in flights if not forced and order >= minimum), None
            )
            if pending is None:
                flight = Future()
                order = next(READ_ORDER)
                flights.append((flight, fresh, order))
        if pending is not None:
            return pending.result().snapshot(self.clock())
        sample = None
        try:
            sample = Sample(fetch(), self.clock(), order=order)
        except BaseException as error:
            flight.set_exception(error)
            raise
        else:
            flight.set_result(sample)
            return sample.snapshot(self.clock())
        finally:
            with self.lock:
                flights = self.pending.get(key, [])
                entry = (flight, fresh, order)
                if entry in flights:
                    if sample is None:
                        flights.remove(entry)
                    else:
                        del flights[:flights.index(entry) + 1]
                        self.samples.pop(key, None)
                        if sample.data is not None:
                            self.samples[key] = sample
                        if len(self.samples) > 256:
                            self.samples.popitem(last=False)
                    if not flights:
                        del self.pending[key]


class ProjectPoll:
    def __init__(self, project, transport, quota, clock):
        self.reads = RepositoryReads(project, transport, quota)
        self.demand = RepositoryReads(project, transport, quota)
        self.ci = RepositoryReads(project, transport, quota)
        self.ci_lock = Lock()
        self.lookup = IssueLookup(RepositoryReads(project, transport, quota), clock, STALE_AFTER)
        self.job_samples = OrderedDict()
        self.log_samples = OrderedDict()
        self.annotation_samples = OrderedDict()
        self.attempt_samples = OrderedDict()
        self.commit_shas = OrderedDict()
        self.artifact_samples = OrderedDict()
        self.commit_samples = OrderedDict()
        self.card_requests = {}
        self.details = IssueDetails(project, transport, quota)
        self.card_scan = CardScan(project, transport, quota)
        self.next_at = clock()
        self.scan_at = self.next_at + CARD_SCAN_INTERVAL
        self.samples = {source: Sample() for source in (*SOURCES, "issue_details")}
        self.poll_lock = Lock()
        self.state_lock = Lock()

    def snapshot(self, now, number=None):
        with self.state_lock:
            samples = self.samples.copy()
            pending = self.card_requests.get(number, 0)
        sources = {name: sample.snapshot(now) for name, sample in samples.items()}
        if number is None:
            return sources
        return sources, samples["issues"].order, pending

    def publish(self, **samples):
        with self.state_lock:
            self.samples.update(samples)

    def invalidate_card(self, number):
        with self.state_lock:
            self.card_requests[number] = next(READ_ORDER)
            return self.card_requests[number]

    def scheduled_at(self):
        with self.state_lock:
            return self.next_at

    def schedule(self, at):
        with self.state_lock:
            self.next_at = at


class Poller:
    """Construct with loaded project configs and an authenticated transport."""

    def __init__(self, projects, transport, *, clock=time, hourly_limits=None, floor=250):
        self._clock = clock
        self.issue_cache = IssueCache(clock)
        self._transport = transport
        self._quota = Quota(clock, hourly_limits, floor)
        self._projects = {
            project["repository"]: ProjectPoll(project, transport, self._quota, clock)
            for project in projects
        }

    def snapshot(self, repository):
        return self._projects[repository].snapshot(self._clock())

    def issue_snapshot(self, repository, number):
        return self._projects[repository].snapshot(self._clock(), number)

    def issue(self, repository, number):
        project = self._projects[repository]
        row = project.demand.issue(number)
        return (row, project.details.read(row, project.demand)) if row is not None else None

    def lookup_issue(self, repository, field, value):
        project = self._projects[repository]
        if field == "number":
            with project.state_lock:
                sample = project.samples["issues"]
            now = self._clock()
            if sample.last_good_at is not None and now - sample.last_good_at < STALE_AFTER:
                if row := sample.data.get(value):
                    return [issue_summary(row)]
        return project.lookup.find(field, value)

    def comments(self, repository, number):
        project = self._projects[repository]
        return project.demand.comments(number)

    def jobs(self, repository, run_id):
        project = self._projects[repository]
        return self._sample(project, project.job_samples, run_id, project.ci.jobs)

    def attempt_jobs(self, repository, run_id, attempt, deadline):
        project = self._projects[repository]
        return self._sample(project, project.attempt_samples, run_id,
                            lambda number: project.ci.attempt_jobs(number, deadline), deadline,
                            fresh=lambda data: data["attempt"] == attempt)

    def job_errors(self, repository, job_id, *, ranked=False, deadline=UNBOUNDED):
        project = self._projects[repository]
        sample = self._sample(project, project.log_samples, (job_id, ranked),
                              lambda key: project.ci.job_errors(job_id, deadline, first=not ranked), deadline,
                              fresh=lambda data: True, keep=lambda data: data["final"])
        data = sample["data"]
        if data is None:
            return sample
        if ranked:
            return sample | {"data": data | {"lines": [line for _, _, line in sorted(
                data["lines"], key=lambda row: (row[1], row[0]))]}}
        return sample | {"data": [line for _, _, line in data["lines"]][:40], "incomplete": data["stopped"]}

    def annotations(self, repository, job_id, deadline):
        project = self._projects[repository]
        samples = project.annotation_samples
        if error := self._acquire(project, deadline):
            return replace(samples.get(job_id, Sample()), error=error).snapshot(self._clock())
        try:
            before = samples.get(job_id, Sample({"failures": [], "page": 1}))
            progress = deepcopy(before.data)
            error = None
            if progress["page"] is not None:
                try:
                    project.ci.annotations(job_id, progress, deadline)
                except READ_ERRORS as caught:
                    error = read_error(caught)
            self._store(samples, job_id, Sample(progress, self._clock()))
            return Sample(progress, self._clock(), error).snapshot(self._clock())
        finally:
            project.ci_lock.release()

    def artifacts(self, repository, run_id, name, deadline):
        project = self._projects[repository]
        return self._sample(project, project.artifact_samples, (run_id, name),
                            lambda key: project.ci.artifacts(*key, deadline=deadline), deadline)

    def commit(self, repository, sha, deadline):
        project = self._projects[repository]
        return self._sample(project, project.commit_shas, sha, lambda key: project.ci.commit(key, deadline), deadline,
                            fresh=lambda data: True, keep=lambda data: data is not None)

    def commit_runs(self, repository, sha, deadline):
        project = self._projects[repository]
        return self._sample(project, project.commit_samples, sha,
                            lambda key: project.ci.commit_runs(key, deadline), deadline)

    def artifact(self, repository, artifact_id, deadline):
        return self._projects[repository].ci.artifact(artifact_id, deadline)

    def _acquire(self, project, deadline):
        try:
            wait = deadline.timeout("waiting for another CI read", TIMEOUT_MAX)
        except DeadlineReached as error:
            return str(error)
        if not project.ci_lock.acquire(timeout=wait):
            return "time budget reached waiting for another CI read"
        return None

    def _sample(self, project, samples, key, read, deadline=UNBOUNDED, *, fresh=None, keep=None):
        if error := self._acquire(project, deadline):
            return replace(samples.get(key, Sample()), error=error).snapshot(self._clock())
        try:
            before = samples.get(key, Sample())
            if fresh and before.last_good_at is not None and fresh(before.data):
                samples.move_to_end(key)
                return before.snapshot(self._clock())
            try:
                sample = Sample(read(key), self._clock())
            except READ_ERRORS as error:
                return replace(before, error=read_error(error)).snapshot(self._clock())
            if keep is None or keep(sample.data):
                self._store(samples, key, sample)
            return sample.snapshot(self._clock())
        finally:
            project.ci_lock.release()

    def _store(self, samples, key, sample):
        samples[key] = sample
        samples.move_to_end(key)
        if len(samples) > 128:
            samples.popitem(last=False)

    def card_field(self, item, field):
        return self._quota.request("graphql", "card_field", lambda: self._transport.graphql(
            CARD_FIELD, {"item": item, "field": field}
        ))

    def invalidate_card(self, repository, number):
        return self._projects[repository].invalidate_card(number)

    def status(self):
        budgets = self._quota.status()
        return budgets | {
            "next_poll_at": {name: project.scheduled_at() for name, project in self._projects.items()},
        }

    def poll(self, repository=None):
        """Poll the due projects once, or select a single configured repository."""
        projects = self._projects.values() if repository is None else (self._projects[repository],)
        for project in projects:
            self._poll_project(project)

    def run(self, stop):
        """Poll independently until the caller sets its threading.Event."""
        threads = [Thread(target=self._run_project, args=(name, project, stop))
                   for name, project in self._projects.items()]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    def _run_project(self, name, project, stop):
        while not stop.wait(max(0, project.scheduled_at() - self._clock())):
            self.poll(name)

    def _poll_project(self, project):
        if not project.poll_lock.acquire(blocking=False):
            return
        try:
            start = self._clock()
            if start < project.scheduled_at():
                return
            project.schedule(start + INTERVAL)
            issues = self._read(project, "issues")
            for source in SOURCES[1:]:
                project.publish(**{source: self._read(project, source)})
            detail_sample = project.samples["issue_details"]
            requested = {}
            if issues.last_good_at is not None:
                if start >= project.scan_at:
                    project.scan_at = start + CARD_SCAN_INTERVAL
                    for number in project.card_scan.changed():
                        project.invalidate_card(number)
                with project.state_lock:
                    requested = dict(project.card_requests)
                data, error = project.details.refresh(issues.data, project.reads, requested)
                at = detail_sample.last_good_at if error else issues.last_good_at
                detail_sample = Sample(data, at, error or issues.error)
            with project.state_lock:
                project.samples.update(issues=issues, issue_details=detail_sample)
                for number, revision in requested.items():
                    if (project.card_requests.get(number) == revision
                            and (number not in issues.data
                                 or detail_sample.data.get(number, {}).get("card_revision") == revision)):
                        del project.card_requests[number]
            budgets = self._quota.status()
            slow = any(budget["available"] < budget["floor"] or budget["retry_at"] is not None
                       for budget in budgets.values())
            project.schedule(start + (SLOW_INTERVAL if slow else INTERVAL))
        except Exception as error:
            project.publish(**{name: replace(sample, error=type(error).__name__)
                               for name, sample in project.samples.items()})
            project.schedule(max(project.scheduled_at(), self._clock() + INTERVAL))
        finally:
            project.poll_lock.release()

    def _read(self, project, source):
        order = next(READ_ORDER)
        try:
            data = getattr(project.reads, source)()
        except READ_ERRORS as error:
            before = project.samples[source]
            message = str(error) if isinstance(error, PollUnavailable) else type(error).__name__
            return replace(before, error=message)
        return Sample(data, self._clock(), order=order)
