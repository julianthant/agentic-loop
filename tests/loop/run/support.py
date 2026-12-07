import tempfile
import unittest
from pathlib import Path
from time import monotonic, sleep, time

from fleet.github.checkout import PullResult
from fleet.loop.run import Loop, Project, relays
from fleet.loop.run.jobs import Jobs
from fleet.orca.fake import FakeOrca
from fleet.store import LeaseSession, open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading
from fleet.tracking.api import Project as TrackedProject, Tracking

ROUTE = "codex/gpt-sol/medium"
MACHINE = {"tiers": {"normal": [ROUTE], "hard": ["claude/opus/medium"]}, "limits": {}, "roles": {},
           "accounts": {"local_host": "mac", "acct-pc": {"agent": "codex", "hosts": ["pc"]},
                        **{f"acct-{name}": {"agent": "codex", "hosts": ["mac"]}
                           for name in ("mac", "mac-2", "plus", "spare")}}}
REPO = "example-org/example-app"


def quiet_pull(path, branch):
    return PullResult("up to date")


def drain_relays(timeout=5):
    deadline = monotonic() + timeout
    while relays._RUNNING and monotonic() < deadline:
        sleep(0.01)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FakeTracking:
    url = "https://tracking.example"

    def __init__(self, rows):
        self.rows = rows
        self.lookup_rows = []
        self.cards = []
        self.branch_heads = {}
        self.pull_requests = {}
        self.workflow_runs = {}

    def issues(self, repo):
        return self.rows

    def issue(self, repo, number):
        return next(row for row in self.rows if row["number"] == number)

    def fresh_issue(self, repo, number):
        return next(row for row in self.rows + self.lookup_rows if row["number"] == number)

    def heads(self, repo):
        return self.branch_heads

    def pulls(self, repo):
        return self.pull_requests

    def runs(self, repo):
        return self.workflow_runs

    def task_workflow(self, repo):
        return "ci.yml"

    def issues_by_prefix(self, repo, prefix):
        return [row for row in self.rows + self.lookup_rows if row["title"].startswith(prefix)]

    def write_card(self, repo, number, field, value):
        self.cards.append((number, field, value))
        for row in self.rows:
            if row["number"] == number:
                key = "text" if field in ("agent", "step") else "name"
                row["card"][field] = None if value is None else {key: value}


def row(number=1, status="Todo", body="Tier: normal\nKind: backend\nBranch: `task/a`"):
    return {"number": number, "title": f"ticket {number}", "state": "open", "body": body,
            "type": {"name": "Task"}, "milestone": {"title": "M1"}, "blocked_by": [], "card": {"status": {"name": status}},
            "pull_request": None}


class LoopCase(unittest.TestCase):
    hosts = ("mac",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.project = Project(REPO, self.dir, self.dir / "project.sqlite3", "main",
                               {host: f"/checkouts/{host}" for host in self.hosts})
        self.accounts = AccountsStore(self.dir / "accounts.sqlite3")
        tracking = Tracking({REPO: TrackedProject(self.project.database)}, None, accounts_database=self.accounts.path)
        tracking.register_projects()
        self.accounts.record_pass({AccountKey(host, "codex", f"acct-{host}"): UsageReading(time(), ())
                                   for host in self.hosts}, now=time())
        self.orcas = {host: FakeOrca() for host in self.hosts}
        self.reads = 0
        self.tracking = FakeTracking([row()])
        self.clock = Clock(time())
        self.logs = []
        self.jobs = Jobs(clock=self.clock)
        self.addCleanup(self.jobs.wait, 5)
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE,
                         run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append,
                         read_usage=self.read_usage, pull=quiet_pull)

    def read_usage(self):
        self.reads += 1

    def check(self, request_id=0):
        result = self.loop.check(request_id)
        self.jobs.wait(5)
        drain_relays()
        return result

    def leases(self):
        with open_project(self.project.database) as store:
            return store.list_leases()

    def open_lease(self, *, host="mac", age, issue=1, account=None):
        session = LeaseSession(f"ctx_old_{issue}", f"term_old_{issue}", host, account or f"acct-{host}", ROUTE, "normal")
        with open_project(self.project.database, clock=lambda: self.clock.now - age) as store:
            store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)
