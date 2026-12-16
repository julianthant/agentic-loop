from collections import OrderedDict
from concurrent.futures import Future
from contextvars import copy_context
from copy import deepcopy
from dataclasses import replace
from http.client import HTTPException
from queue import Empty, SimpleQueue
from threading import TIMEOUT_MAX, Lock, Thread
from time import time

from .deadline import UNBOUNDED, Deadline, DeadlineReached
from .details import CARD_FIELD
from .lookup import issue_summary
from .project import CARD_SCAN_INTERVAL, SOURCES, STALE_AFTER, ProjectPoll, Sample, with_oldest
from .quota import BudgetReached, PollUnavailable, Quota
from .rest import reusable_runs
from .snapshot import NAME as SNAPSHOT_NAME, load, log_line, save
from .transport import ISSUE_DEADLINE, GitHubTransport, Response

__all__ = ["SNAPSHOT_NAME", "GitHubTransport", "Poller", "Response", "with_oldest"]

INTERVAL = 3
SLOW_INTERVAL = 12
ISSUE_READ_SECONDS = 4
READ_ERRORS = (PollUnavailable, OSError, HTTPException, ValueError, KeyError, TypeError)


def read_error(error):
    if isinstance(error, BudgetReached):
        return error.fields()
    if isinstance(error, (PollUnavailable, TimeoutError)):
        return str(error) or type(error).__name__
    return type(error).__name__


class IssueReadTimeout(PollUnavailable):
    pass


def issue_deadline():
    return Deadline(ISSUE_READ_SECONDS)


def _timeout(key):
    source = "comments" if key[2:3] == ("comments",) else "issue details and links"
    if key[2:3] == (True,):
        source += " or comments"
    return IssueReadTimeout(f"issue read timed out waiting for {source} (#{key[1]})")


def _fetch_before(fetch, deadline, key):
    if deadline.expired:
        raise _timeout(key)
    results = SimpleQueue()

    def run():
        ISSUE_DEADLINE.set(deadline)
        try:
            results.put((fetch(), None))
        except BaseException as error:
            results.put((None, error))

    Thread(target=copy_context().run, args=(run,), daemon=True).start()
    try:
        data, error = results.get(timeout=max(0, deadline.left()))
    except Empty:
        raise _timeout(key) from None
    if deadline.expired:
        raise _timeout(key)
    if error is not None:
        raise error
    return data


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

    def read(self, key, fetch, *, fresh, bounded=False, deadline=None):
        deadline = deadline or issue_deadline()
        if fresh:
            return Sample(_fetch_before(fetch, deadline, key), self.clock()).snapshot(self.clock())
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
            try:
                return flight.result(timeout=max(0, deadline.left())).snapshot(self.clock())
            except TimeoutError:
                if flight.done():
                    return flight.result().snapshot(self.clock())
                raise _timeout(key) from None
        try:
            sample = Sample(_fetch_before(fetch, deadline, key), started if bounded else self.clock())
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


class Poller:
    def __init__(self, projects, transport, *, clock=time, hourly_limits=None, floor=250):
        self._clock = clock
        self.issue_flights = IssueFlights(clock)
        self._transport = transport
        self._quota = Quota(clock, hourly_limits, floor)
        self._projects = {project["repository"]: ProjectPoll(project, transport, self._quota, clock)
                          for project in projects}
        self._log = log_line

    def keep_snapshots(self, paths, *, log=log_line):
        self._log = log
        for repository, path in paths.items():
            load(self._projects[repository], repository, path, log)

    def snapshot(self, repository):
        return self.list_snapshot(repository)[0]

    def list_snapshot(self, repository):
        return self._projects[repository].snapshot(self._clock())

    def sources(self, repository):
        return self._projects[repository].sources(self._clock())

    def issue_snapshot(self, repository, number):
        return self._projects[repository].snapshot(self._clock(), number)

    def issue(self, repository, number, *, caller="issues"):
        project = self._projects[repository]
        with project.state_lock:
            cold = project.samples["issues"].last_good_at is None
        row = project.demand.issue(number, caller=caller)
        return (row, project.details.read(row, project.demand, caller, cold)) if row is not None else None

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
        discussions = self._projects[repository].discussion()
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

    def commit_runs(self, repository, sha, deadline, *, resume=False, refresh=False):
        project = self._projects[repository]
        def fresh(sample):
            with project.state_lock:
                recent = project.samples["runs"]
            return reusable_runs(sample, sha, recent, self._clock(), 0 if resume else INTERVAL)
        result = self._sample(project, project.commit_samples, sha, lambda key: project.ci.commit_runs(key, deadline),
                              deadline, fresh=None if refresh else fresh)
        return result if result["error"] else result | {"stale": False}

    def dispatch_workflow(self, repository, name, deadline):
        project = self._projects[repository]
        return self._sample(project, project.workflow_samples, name,
                            lambda key: project.ci.dispatch_workflow(key, deadline), deadline)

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
        names = self._projects if repository is None else (repository,)
        for name in names:
            self._poll_project(self._projects[name], name)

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

    def _poll_project(self, project, repository):
        if not project.poll_lock.acquire(blocking=False):
            return
        try:
            start = self._clock()
            if start < project.scheduled_at():
                return
            project.schedule(start + INTERVAL)
            issues = self._read(project, "issues", start)
            if start >= project.scan_at:
                project.scan_at = start + CARD_SCAN_INTERVAL
                for number in project.card_scan.changed(start):
                    project.invalidate_card(number)
            with project.state_lock:
                requested = dict(project.card_requests)
            try:
                discussions = Sample(project.reads.repository_comments(start), self._clock())
            except READ_ERRORS as error:
                discussions = Sample(error=read_error(error))
            with project.state_lock:
                project.discussions = discussions
                project.retire(comments=discussions)
            for source in SOURCES[1:]:
                project.publish(**{source: self._read(project, source)})
            issues, detail_sample = self._details(project, issues, requested, start)
            if issues.error:
                requested = {}
            with project.state_lock:
                if not issues.error:
                    project.issue_observation = object()
                project.samples.update(issues=issues, issue_details=detail_sample)
                project.retire(issues=issues, issue_details=detail_sample)
                for number, revision in requested.items():
                    if (project.card_requests.get(number) == revision
                            and (number not in issues.data
                                 or detail_sample.data.get(number, {}).get("card_revision") == revision)):
                        del project.card_requests[number]
            budgets = self._quota.status()
            slow = any(budget["available"] < budget["floor"] or budget["retry_at"] is not None
                       for budget in budgets.values())
            project.schedule(start + (SLOW_INTERVAL if slow else INTERVAL))
            save(project, repository, (issues, detail_sample, discussions), self._clock(), self._log)
        except Exception as error:
            project.publish(**{name: replace(sample, error=type(error).__name__)
                               for name, sample in project.samples.items()})
            project.schedule(max(project.scheduled_at(), self._clock() + INTERVAL))
        finally:
            project.poll_lock.release()

    def _read(self, project, source, *args):
        start = self._clock()
        try:
            data = getattr(project.reads, source)(*args)
        except READ_ERRORS as error:
            before = project.samples[source]
            message = read_error(error) if isinstance(error, PollUnavailable) else type(error).__name__
            return replace(before, error=message, duration_seconds=max(0, self._clock() - start))
        end = self._clock()
        return Sample(data, end, duration_seconds=max(0, end - start))

    def _details(self, project, issues, requested, start):
        before = project.samples["issue_details"]
        if issues.last_good_at is None:
            return issues, before
        began = self._clock()
        data, error = project.details.refresh(issues.data, project.reads, {} if issues.error else requested,
                                              poll_start=start)
        now = self._clock()
        duration = max(0, now - began)
        if not issues.error and now - issues.last_good_at >= STALE_AFTER / 3:
            latest = self._read(project, "issues", now)
            if latest.error:
                return latest, replace(before, duration_seconds=duration)
            if latest.data != issues.data:
                began = self._clock()
                data, error = project.details.refresh(latest.data, project.reads, requested,
                                                      poll_start=now, recheck=bool(error))
                duration += max(0, self._clock() - began)
            issues = latest
        at = before.last_good_at if error else issues.last_good_at
        return issues, Sample(data, at, error or issues.error, duration)
