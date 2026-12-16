import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from time import time
from unittest.mock import patch

from fleet.cli import main
from fleet.orca.fake import FakeOrca
from fleet.store import open_project
from fleet.store.accounts import AccountKey, AccountsStore, UsageReading
from fleet.tracking.api import Project, Tracking
from tests.loop.run.support import FakeTracking, row
from tests.config import write_workflows

REPO = "example-org/example-app"
SOL = "codex/gpt-sol/medium"
OPUS = "claude/opus/medium"
CODEX_ACCOUNT = """[accounts.acct-codex]
orca_id = "provider-id"
agent = "codex"
hosts = ["mac"]
"""
MACHINE = f"""
orca_route = ["codex", "claude"]
[tiers]
normal = ["{SOL}", "{OPUS}"]
hard = ["{OPUS}"]

[roles]
planner = "claude/fable/medium"
orchestrator = "claude/opus/medium"
audit_lead = "claude/opus/medium"
audit_workers = ["grok/grok-fast/high", "claude/haiku/high"]

[accounts]
local_host = "mac"
{CODEX_ACCOUNT}[accounts.acct-claude]
agent = "claude"
hosts = ["mac"]

[loop]
paused = true

[limits]
acct-codex = {{ sessions = 1 }}
"""


class ProvableOrca(FakeOrca):
    def start_worker(self, **fields):
        return super().start_worker(**fields) | {"pane": "pane-1", "execution_host": "host-a"}

    def worker_state(self, dispatch, timeout=20, *, terminal=None):
        for worker in self.workers:
            if worker["dispatchId"] == dispatch and worker["state"] == "ready" and dispatch not in self.harness:
                return {"worker": {"agentTerminalHandle": worker["terminal"], "state": "ready"}}
        return super().worker_state(dispatch, timeout, terminal=terminal)

    def call(self, *args, **_):
        if args[:2] == ("orchestration", "request-show"):
            return super().call(*args, **_)
        if args[:2] == ("terminal", "list"):
            return {"terminals": [{"handle": worker["terminal"], "recordedPaneKey": "pane-1", "executionHostId": "host-a"}
                                  for worker in self.workers if worker["state"] == "ready"],
                    "hostScope": {"hostIds": ["host-a"]}}
        if args[:2] != ("terminal", "close"):
            raise AttributeError("call")
        for worker in self.workers:
            if worker["terminal"] == args[3]:
                return self.stop_worker(worker["dispatchId"], terminal=args[3])
        self.close_terminal(args[3])
        return {}


class ControlsCase(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = directory / "app"
        self.root.mkdir()
        (self.root / ".gitignore").write_text("roadmap/\n", encoding="utf-8")
        write_workflows(self.root, "release.yml")
        (self.root / "fleet.toml").write_text(
            f'repository = "{REPO}"\nboard = 1\nbase_branch = "main"\ntask_ci_workflow = "ci.yml"\n'
            'release_workflow = "release.yml"\nstaging_branch = "staging"\nproduction_branch = "main"\n'
            '[hosts.mac]\ncheckout = "app"\n', encoding="utf-8")
        self.config = config = directory / "config"
        config.mkdir()
        (config / "config.toml").write_text(MACHINE, encoding="utf-8")
        self.accounts = AccountsStore(config / "accounts.sqlite3")
        self.accounts.record_check("loop_run", {"checked_at": time(), "run": "run_fleet"})
        self.accounts.record_pass(
            {AccountKey("mac", agent, f"acct-{agent}"): UsageReading(time(), ()) for agent in ("codex", "claude")},
            now=time())
        self.database = self.root / "roadmap" / "project.sqlite3"
        self.database.parent.mkdir()
        Tracking({REPO: Project(self.database)}, None, accounts_database=self.accounts.path).register_projects()
        self.enterContext(patch("fleet.loop.run.actions.git", return_value=(0, "1" * 40)))
        self.orca = ProvableOrca()
        self.tracking = FakeTracking([row(7), row(8, body="Tier: hard\nKind: backend\nBranch: task/b")])
        self.enterContext(patch.dict("os.environ", {"FLEET_CONFIG_DIR": str(config), "ORCA_AGENT_LAUNCH_TOKEN": ""}))
        self.orcas, self.targets = {"local": self.orca}, []
        self.enterContext(patch("fleet.cli.start.Orca", self.orca_at))
        self.enterContext(patch("fleet.cli.start.TrackingClient", lambda url, token: self.tracking))
        self.enterContext(patch("fleet.cli.release.write_card", lambda tracking, repo, number, field, value, operation:
                                tracking.write_card(repo, number, field, value) or False))
        self.reads = []
        self.enterContext(patch("fleet.cli.start.check_accounts", self.read_usage))
        self.enterContext(patch("fleet.cli.handoff.check_accounts", self.read_usage))

    def read_usage(self, store, machine):
        self.reads.append(time())
        if getattr(self, "orca_shows", None):
            store.record_pass({key: UsageReading(time(), windows) for key, windows in self.orca_shows.items()}, now=time())

    def orca_at(self, **target):
        self.targets.append(target)
        orca = self.orcas.setdefault(target["environment"], ProvableOrca())
        orca.coordinator = target.get("coordinator")
        return orca

    def allow_successor(self):
        config = self.config / "config.toml"
        config.write_text(config.read_text(encoding="utf-8").replace("sessions = 1", "sessions = 2"), encoding="utf-8")

    def add_remote_host(self):
        with (self.config / "config.toml").open("a", encoding="utf-8") as config:
            config.write('\n[hosts.pc]\nenvironment = "Paired PC"\n'
                         '[accounts.acct-pc]\nagent = "codex"\nhosts = ["pc"]\n')
        with (self.root / "fleet.toml").open("a", encoding="utf-8") as project:
            project.write('[hosts.pc]\ncheckout = "app"\n')
        keys = [AccountKey("mac", "codex", "acct-codex"), AccountKey("mac", "claude", "acct-claude"),
                AccountKey("pc", "codex", "acct-pc")]
        self.accounts.record_pass({key: UsageReading(time(), ()) for key in keys}, now=time())

    def fleet(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*argv, "--project", str(self.root)])
        return code, out.getvalue(), err.getvalue()

    def leases(self):
        with open_project(self.database) as store:
            return store.list_leases()

    def live_workers(self):
        return [worker for worker in self.orca.workers if worker["state"] != "stopped"]

    def starts(self):
        return [fields for name, fields in self.orca.calls if name == "start_worker"]

    def record_terminal(self, terminal):
        self.terminal_at = getattr(self, "terminal_at", time()) + 1
        self.accounts.record_check("loop_run", {
            "checked_at": self.terminal_at, "run": "run_fleet", "terminal": terminal})

    def named_terminals(self):
        return {target["coordinator"] for target in self.targets}
