import tempfile
from dataclasses import replace
import unittest
from pathlib import Path
from threading import Event
from time import monotonic, sleep, time
from unittest.mock import patch

from fleet.github.checkout import PullResult
from fleet.loop.run import Loop, Project, relays
from fleet.loop.run.questions import admit, relay_late_answers
from fleet.loop.run.inputs import TrackingError
from fleet.loop.run.jobs import Jobs
from fleet.orca.fake import FakeOrca
from fleet.store import Decision, DecisionsStore, LeaseSession, open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading
from fleet.tracking.api import Project as TrackedProject, Tracking
from tests.config import write_workflows

ROUTE = "codex/gpt-sol/medium"
MACHINE = {"tiers": {"normal": [ROUTE], "hard": ["claude/opus/medium"]}, "limits": {}, "roles": {}, "failure_ladder": False,
           "accounts": {"local_host": "mac", "acct-pc": {"agent": "codex", "hosts": ["pc"]},
                        **{f"acct-{name}": {"agent": "codex", "hosts": ["mac"]}
                           for name in ("mac", "mac-2", "plus", "spare")}}}
REPO = "example-org/example-app"
STALLED = 60


def quiet_pull(path, branch):
    return PullResult("up to date")


def drain_relays(held=frozenset()):
    deadline = monotonic() + STALLED
    while set(relays._RUNNING) - held:
        if monotonic() > deadline:
            raise AssertionError(f"relays never finished: {list(relays._RUNNING)}")
        sleep(0.01)


def settle(jobs):
    deadline = monotonic() + STALLED
    while running := [key for key, job in list(jobs._jobs.items()) if job["running"]]:
        if monotonic() > deadline:
            raise AssertionError(f"jobs never finished: {running}")
        jobs.wait(STALLED)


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
        self.active_status = {}
        self.status_options = ["Todo", "Blocked", "Active", "Waiting", "Held", "Done"]
        self.branch_heads = {}
        self.pull_requests = {}
        self.workflow_runs = {}

    def issues(self, repo):
        return self.rows

    def issue(self, repo, number):
        return next(row for row in self.rows if row["number"] == number)

    def fresh_issue(self, repo, number):
        return next(row for row in self.rows + self.lookup_rows if row["number"] == number)

    def start_issue(self, repo, number):
        return self.fresh_issue(repo, number)

    def fresh_comments(self, repo, number):
        return self.issue(repo, number).get("comments", [])

    def heads(self, repo):
        return self.branch_heads

    def pulls(self, repo):
        return self.pull_requests

    def runs(self, repo):
        return self.workflow_runs

    def polled_runs(self, repo):
        return self.runs(repo)

    def fresh_runs(self, repo, sha):
        return self.commit_runs(repo, sha)

    def task_workflow(self, repo):
        return "ci.yml"

    def issues_by_prefix(self, repo, prefix):
        return [row for row in self.rows + self.lookup_rows if row["title"].startswith(prefix)]

    def write_labels(self, repo, number, add, remove):
        ticket = self.issue(repo, number)
        labels = {item["name"] for item in ticket.get("labels", [])}
        ticket["labels"] = [{"name": name} for name in sorted((labels | add) - remove)]
        return add - labels, remove & labels

    def write_card(self, repo, number, field, value):
        if field == "status" and value is not None:
            matches = [name for name in self.status_options if name.casefold() == value.casefold()]
            if len(matches) != 1:
                raise TrackingError(f"Unknown or ambiguous card field option {value!r}. "
                                    f"Valid options: {', '.join(self.status_options)}")
            value = matches[0]
        self.cards.append((number, field, value))
        for row in self.rows:
            if row["number"] == number:
                key = "text" if field in ("agent", "step") else "name"
                row["card"][field] = None if value is None else {key: value}


def row(number=1, status="Todo", body="Tier: normal\nKind: backend\nBranch: `task/a`"):
    return {"number": number, "title": f"ticket {number}", "state": "open", "body": body,
            "type": {"name": "Task"}, "milestone": {"title": "M1"}, "blocked_by": [], "card": {"status": {"name": status}},
            "pull_request": None}


def held_blocker(number):
    return row(number, status="Held") | {"labels": [{"name": "held"}]}


class LoopOrca(FakeOrca):
    def worker_state(self, dispatch, timeout=20, *, terminal=None):
        if dispatch in self.harness:
            result = super().worker_state(dispatch, timeout, terminal=terminal)
        else:
            self.record("worker_state", dispatch=dispatch)
            result = {}
        if getattr(self, "lease_terminals", {}).get(dispatch) == terminal and terminal:
            return {"terminalResource": {"terminalHandle": terminal}} | result
        for worker in self.workers:
            if worker.get("dispatchId") == dispatch and terminal == worker.get("terminal"):
                return {"terminalResource": {"terminalHandle": terminal}} | result
        return result

    def stop_worker(self, dispatch, *, terminal=None):
        result = super().stop_worker(dispatch, terminal=terminal)
        shown = self.harness.get(dispatch) or {}
        self.harness[dispatch] = shown | {"worker": (shown.get("worker") or {}) | {"state": "stopped"}}
        return result


class LoopCase(unittest.TestCase):
    hosts = ("mac",)
    orca_type = LoopOrca

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.project = Project(REPO, self.dir, self.dir / "project.sqlite3", "main",
                               {host: f"/checkouts/{host}" for host in self.hosts})
        hosts = "".join(f'[hosts.{host}]\ncheckout = "/checkouts/{host}"\n' for host in self.hosts)
        write_workflows(self.dir, "ci.yml", "release.yml")
        (self.dir / "fleet.toml").write_text(
            f'repository = "{REPO}"\nboard = 1\nbase_branch = "main"\ntask_ci_workflow = "ci.yml"\n'
            f'release_workflow = "ci.yml"\nstaging_branch = "staging"\nproduction_branch = "production"\n{hosts}')
        self.accounts = AccountsStore(self.dir / "accounts.sqlite3")
        tracking = Tracking({REPO: TrackedProject(self.project.database)}, None, accounts_database=self.accounts.path)
        tracking.register_projects()
        self.accounts.record_pass({AccountKey(host, "codex", f"acct-{host}"): UsageReading(time(), ())
                                   for host in self.hosts}, now=time())
        self.enterContext(patch("fleet.loop.run.actions.git", return_value=(0, "1" * 40)))
        self.orcas = {host: self.orca_type() for host in self.hosts}
        self.reads = 0
        self.tracking = FakeTracking([row()])
        self.clock = Clock(time())
        self.logs = []
        self.jobs = Jobs(clock=self.clock)
        self.addCleanup(self.jobs.wait, STALLED)
        self.loop = Loop([self.project], self.tracking, self.orcas, self.accounts, MACHINE,
                         run="run_fleet", clock=self.clock, jobs=self.jobs, log=self.logs.append,
                         read_usage=self.read_usage, pull=quiet_pull)

    def read_usage(self):
        self.reads += 1

    def check(self, request_id=0):
        result = self.loop.check(request_id)
        settle(self.jobs)
        drain_relays()
        return result

    def started(self, **match):
        for _ in range(4):
            found = [action for action in self.check()["actions"] if action["kind"] == "start"
                     and action["state"].startswith("started") and match.items() <= action.items()]
            if found:
                return found
        return found

    def leases(self):
        with open_project(self.project.database) as store:
            return store.list_leases()

    def open_lease(self, *, host="mac", age, issue=1, account=None):
        session = LeaseSession(f"ctx_old_{issue}", f"term_old_{issue}", host, account or f"acct-{host}", ROUTE, "normal")
        if isinstance(orca := self.orcas.get(host), LoopOrca):
            orca.lease_terminals = getattr(orca, "lease_terminals", {}) | {session.dispatch: session.terminal}
        with open_project(self.project.database, clock=lambda: self.clock.now - age) as store:
            store.open_lease(issue, "coder", repository=REPO, stage="Coding", session=session)


class AskerCase(LoopCase):
    def setUp(self):
        super().setUp()
        self.decisions = DecisionsStore(self.accounts.path)
        self.orca = self.orcas["mac"]
        self.open_lease(age=60)
        self.open_lease(age=60, issue=2)
        self.first, self.second = self.leases()

    def ask(self, sender, question, answer=None, forward_id=None):
        self.decisions.add(Decision(question, "question", sender, "#1: Merge?", "Merge?", self.clock.now,
                                    forward_id=forward_id or f"{question}_fwd", answer=answer))

    def admit(self, lease, work=None):
        ran = []
        result = admit(self.orca, self.accounts.path, self.logs.append, [self.project], self.project, lease,
                       work or (lambda current: ran.append(current.session.dispatch) or "ran"), accounts=None)
        return result, ran

    def questions(self):
        with open_project(self.project.database) as store:
            return {row["id"]: row["dispatch"] for row in store._connection.execute("SELECT id, dispatch FROM questions")}

    def calls(self, method):
        return [fields for name, fields in self.orca.calls if name == method]

    def park(self, method, blocked):
        return self.park_on(self.orca, method, blocked)

    def park_on(self, target, method, blocked):
        parked, release, original = Event(), Event(), getattr(target, method)

        def held(*args, **kwargs):
            if blocked(*args, **kwargs):
                parked.set()
                if not release.wait(STALLED):
                    raise AssertionError("the parked call was never released")
            return original(*args, **kwargs)

        self.enterContext(patch.object(target, method, held))
        self.addCleanup(self.drain, release)
        return parked, release

    def drain(self, release):
        release.set()
        drain_relays()

    def late(self):
        with open_project(self.project.database) as store:
            store.hold_answer("msg_1", self.first.session.dispatch, "Answer 1.")
            store.restart_session(self.first, replace(self.first.session, dispatch="ctx_new_1", terminal="term_new_1"))

    def relay_late(self):
        relay_late_answers([self.project], self.orcas, self.logs.append, self.accounts.path)
        drain_relays()

    def sent_to(self):
        return [call["to"] for call in self.calls("send_mail")]

    def delivered(self):
        return {(call["to"], call["request"]) for call in self.calls("send_mail")}
