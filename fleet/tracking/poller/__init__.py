from collections import OrderedDict
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass, replace
from http.client import HTTPException
from threading import TIMEOUT_MAX, Lock, Thread
from time import time

from .cards import CardScan
from .deadline import UNBOUNDED, DeadlineReached
from .details import CARD_FIELD, IssueDetails
from .lookup import IssueLookup, issue_summary
from .quota import BudgetReached, PollUnavailable, Quota
from .rest import RepositoryReads, reusable_runs
from .transport import GitHubTransport, Response

__all__ = ["GitHubTransport", "Poller", "Response"]

INTERVAL = 3
SLOW_INTERVAL = 12
CARD_SCAN_INTERVAL = 30
STALE_AFTER = 30
SOURCES = ("issues", "pulls", "heads", "runs", "milestones")
READ_ERRORS = (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError)


def read_error(error):
    if isinstance(error, BudgetReached):
        return error.fields()
    if isinstance(error, (PollUnavailable, TimeoutError)):
        return str(error) or type(error).__name__
    return type(error).__name__


@dataclass(frozen=True)
class Sample:
    data: object = None
    last_good_at: float | None = None
    error: str | dict | None = None

    def status(self, now):
        age = None if self.last_good_at is None else max(0, now - self.last_good_at)
        return {
            "last_good_at": self.last_good_at,
            "age_seconds": age,
            "stale": age is None or age >= STALE_AFTER,
            **(self.error if isinstance(self.error, dict) else {"error": self.error}),
        }

    def snapshot(self, now):
        return {"data": deepcopy(self.data)} | self.status(now)


class IssueFlights:
    def __init__(self, clock):
        self.clock = clock
        self.lock = Lock()
        self.pending = {}
        self.recent = OrderedDict()

    def invalidate(self, repo, number):
        with self.lock:
            for reads in (self.pending, self.recent):
                for key in list(reads):
                    if key[:2] == (repo, number):
                        del reads[key]

    def read(self, key, fetch, *, fresh, bounded=False):
        if fresh:
            return Sample(fetch(), self.clock()).snapshot(self.clock())
        with self.lock:
            started = self.clock()
            if bounded and key in self.recent:
                sample = self.recent[key]
                if 0 <= started - sample.last_good_at < INTERVAL:
                    return sample.snapshot(started)
                del self.recent[key]
            since, flight = self.pending.get(key, (started, None))
            owner = flight is None or flight.done() or (bounded and not 0 <= started - since < INTERVAL)
            if owner:
                flight = Future()
                self.pending[key] = started, flight
        if not owner:
            return flight.result().snapshot(self.clock())
        try:
            sample = Sample(fetch(), started if bounded else self.clock())
        except BaseException as error:
            flight.set_exception(error)
            raise
        else:
            if bounded and sample.data is not None:
                with self.lock:
                    if self.pending.get(key) == (started, flight):
                        self.recent[key] = sample
                        if len(self.recent) > 128:
                            self.recent.popitem(last=False)
            flight.set_result(sample)
            return sample.snapshot(self.clock())
        finally:
            with self.lock:
                if self.pending.get(key) == (started, flight):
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
        self.discussions = Sample()
        self.issue_observation = object()
        self.card_revision = 0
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
            observation = self.issue_observation
            pending = self.card_requests.get(number, 0)
            discussions = self.discussions
        sources = {name: sample.snapshot(now) for name, sample in samples.items()}
        if number is None:
            return sources
        if discussions.data is not None and not discussions.error:
            sources["comments"] = replace(discussions, data=discussions.data.get(number, [])[-1000:]).snapshot(now)
        return sources, observation, pending

    def sources(self, now):
        with self.state_lock:
            samples = self.samples.copy()
        return {name: sample.status(now) for name, sample in samples.items()}

    def publish(self, **samples):
        with self.state_lock:
            self.samples.update(samples)

    def invalidate_card(self, number):
        with self.state_lock:
            self.card_revision += 1
            self.card_requests[number] = self.card_revision
            return self.card_revision

    def scheduled_at(self):
        with self.state_lock:
            return self.next_at

    def schedule(self, at):
        with self.state_lock:
            self.next_at = at


class Poller:
    def __init__(self, projects, transport, *, clock=time, hourly_limits=None, floor=250):
        self._clock = clock
        self.issue_flights = IssueFlights(clock)
        self._transport = transport
        self._quota = Quota(clock, hourly_limits, floor)
        self._projects = {
            project["repository"]: ProjectPoll(project, transport, self._quota, clock)
            for project in projects
        }

    def snapshot(self, repository):
        return self._projects[repository].snapshot(self._clock())

    def sources(self, repository):
        return self._projects[repository].sources(self._clock())

    def issue_snapshot(self, repository, number):
        return self._projects[repository].snapshot(self._clock(), number)

    def issue(self, repository, number, *, caller="issues"):
        project = self._projects[repository]
        row = project.demand.issue(number, caller=caller)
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

    def cached_comments(self, repository, number):
        project = self._projects[repository]
        with project.state_lock:
            discussions = project.discussions
        return [] if discussions.data is None or discussions.error else discussions.data.get(number, [])

    def jobs(self, repository, run_id):
        project = self._projects[repository]
        return self._sample(project, project.job_samples, run_id, project.ci.jobs)

    def attempt_jobs(self, repository, run_id, attempt, deadline):
        project = self._projects[repository]
        return self._sample(project, project.attempt_samples, run_id,
                            lambda number: project.ci.attempt_jobs(number, deadline), deadline,
                            fresh=lambda sample: sample.data["attempt"] == attempt)

    def job_errors(self, repository, job_id, *, ranked=False, deadline=UNBOUNDED):
        project = self._projects[repository]
        sample = self._sample(project, project.log_samples, (job_id, ranked),
                              lambda key: project.ci.job_errors(job_id, deadline, first=not ranked), deadline,
                              fresh=lambda sample: True, keep=lambda data: data["final"])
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
                            fresh=lambda sample: True, keep=lambda data: data is not None)

    def commit_runs(self, repository, sha, deadline, *, resume=False):
        project = self._projects[repository]
        def fresh(sample):
            with project.state_lock:
                recent = project.samples["runs"]
            return reusable_runs(sample, sha, recent, self._clock(), 0 if resume else INTERVAL)

        result = self._sample(project, project.commit_samples, sha,
                              lambda key: project.ci.commit_runs(key, deadline), deadline, fresh=fresh)
        return result if result["error"] else result | {"stale": False}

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
            if fresh and before.last_good_at is not None and fresh(before):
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
        projects = self._projects.values() if repository is None else (self._projects[repository],)
        for project in projects:
            self._poll_project(project)

    def run(self, stop):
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
            if start >= project.scan_at:
                project.scan_at = start + CARD_SCAN_INTERVAL
                for number in project.card_scan.changed(start):
                    project.invalidate_card(number)
            with project.state_lock:
                requested = dict(project.card_requests)
            issues = self._read(project, "issues", start)
            try:
                discussions = Sample(project.reads.repository_comments(start), self._clock())
            except READ_ERRORS as error:
                discussions = Sample(error=read_error(error))
            for source in SOURCES[1:]:
                project.publish(**{source: self._read(project, source)})
            detail_sample = project.samples["issue_details"]
            if issues.error:
                requested = {}
            if issues.last_good_at is not None:
                data, error = project.details.refresh(issues.data, project.reads, requested, poll_start=start)
                at = detail_sample.last_good_at if error else issues.last_good_at
                detail_sample = Sample(data, at, error or issues.error)
            with project.state_lock:
                if not issues.error:
                    project.issue_observation = object()
                project.discussions = discussions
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

    def _read(self, project, source, *args):
        try:
            data = getattr(project.reads, source)(*args)
        except READ_ERRORS as error:
            before = project.samples[source]
            message = read_error(error) if isinstance(error, PollUnavailable) else type(error).__name__
            return replace(before, error=message)
        return Sample(data, self._clock())
