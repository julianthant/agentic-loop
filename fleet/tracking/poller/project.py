from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, replace
from threading import Lock

from .cards import CardScan
from .details import IssueDetails
from .lookup import IssueLookup
from .rest import RepositoryReads

CARD_SCAN_INTERVAL = 30
STALE_AFTER = 30
SOURCES = ("issues", "pulls", "heads", "runs", "milestones")


@dataclass(frozen=True)
class Sample:
    data: object = None
    last_good_at: float | None = None
    error: str | dict | None = None
    duration_seconds: float | None = None

    def status(self, now):
        age = None if self.last_good_at is None else max(0, now - self.last_good_at)
        return {
            "last_good_at": self.last_good_at,
            "age_seconds": age,
            **({"duration_seconds": self.duration_seconds} if self.duration_seconds is not None else {}),
            "stale": age is None or age >= STALE_AFTER,
            **(self.error if isinstance(self.error, dict) else {"error": self.error}),
        }

    def snapshot(self, now):
        return {"data": deepcopy(self.data)} | self.status(now)


def with_oldest(sample, other):
    merged = sample | {"stale": sample["stale"] or other["stale"]}
    if other["last_good_at"] is not None and (sample["last_good_at"] is None
                                              or other["last_good_at"] < sample["last_good_at"]):
        merged |= {"last_good_at": other["last_good_at"], "age_seconds": other["age_seconds"]}
    return merged | ({"restored": True} if other.get("restored") else {})


class ProjectPoll:
    def __init__(self, project, transport, quota, clock):
        self.reads = RepositoryReads(project, transport, quota, links=self.linked)
        self.demand = RepositoryReads(project, transport, quota, found=self.reads.unlisted.found)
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
        self.workflow_samples = OrderedDict()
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
        self.answers = {}
        self.snapshot_path = None
        self.saved_at = None
        self.save_error = None

    def answer(self, name, sample):
        cached = self.answers.get(name) if sample.last_good_at is None else None
        return (sample, {}) if cached is None else (cached, {"restored": True})

    def _selected(self):
        selected = {}
        for name, live in self.samples.items():
            sample, mark = self.answer(name, live)
            selected[name] = (replace(sample, error=live.error) if mark else sample, mark)
        return selected

    def retire(self, **samples):
        for name, sample in samples.items():
            if sample.last_good_at is not None:
                self.answers.pop(name, None)

    def linked(self):
        with self.state_lock:
            return self.samples["issue_details"].data or {}

    def discussion(self):
        with self.state_lock:
            return self.answer("comments", self.discussions)[0]

    def snapshot(self, now, number=None):
        with self.state_lock:
            selected = self._selected()
            observation = self.issue_observation
            pending = self.card_requests.get(number, 0)
            discussions, mark = self.answer("comments", self.discussions)
        sources = {}
        names = selected if number is None else ("issues", "issue_details", "pulls")
        for name in names:
            sample, restored = selected[name]
            if number is not None and name != "pulls" and sample.data is not None:
                rows = sample.data
                sample = replace(sample, data={number: rows[number]} if number in rows else {})
            sources[name] = sample.snapshot(now) | restored
        if sources["issues"]["data"] is not None:
            for other in (sources["issue_details"], discussions.status(now) | mark):
                if other.get("restored"):
                    sources["issues"] = with_oldest(sources["issues"], other)
        if number is None:
            comments = discussions.data if discussions.data is not None and not discussions.error else {}
            return sources, lambda issue: comments.get(issue, [])
        if discussions.data is not None and not discussions.error:
            sources["comments"] = replace(discussions, data=discussions.data.get(number, [])[-1000:]).snapshot(now) | mark
        return sources, observation, pending

    def sources(self, now):
        with self.state_lock:
            selected = self._selected()
        return {name: sample.status(now) | mark for name, (sample, mark) in selected.items()}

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
