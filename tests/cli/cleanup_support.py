import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.orca.advisor import ADVISOR_MARKER
from fleet.store import open_project
from tests.cli.test_finish import REPO, FakeOrcaCli, FakeTracking, invoke, worktree
from tests.config import write_workflows


class ClosedCleanupCase(unittest.TestCase):
    branch = "task/dashboard/ux-audit"

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.path, remote = home / "project", home / "ux", home / "remote"
        self.root.mkdir()
        remote.mkdir()
        write_workflows(self.root, "ci.yml")
        (self.root / "fleet.toml").write_text(
            f'repository = "{REPO}"\nboard = 1\nbase_branch = "main"\n'
            'task_ci_workflow = "ci.yml"\nrelease_workflow = "ci.yml"\nstaging_branch = "main"\n'
            'production_branch = "main"\n[hosts.mac]\ncheckout = "."\n', encoding="utf-8")
        self.command("init", "--bare", "-b", "main", at=remote)
        self.command("init", "-b", "main")
        self.commit("Base")
        self.command("worktree", "add", "-b", self.branch, str(self.path))
        self.commit("Later base")
        self.command("remote", "add", "origin", str(remote))
        self.command("push", "origin", "main")
        self.tracking = FakeTracking(state="closed")
        self.tracking.lease = False
        self.tracking.titles = {15: "dashboard / ux-audit: audit the dashboard"}
        self.listed()
        self.enterContext(patch("fleet.cli.cleanup.load_machine", return_value={
            "accounts": {"local_host": "mac"}, "hosts": {},
        }))

    def command(self, *args, at=None):
        code, result = git(at or self.root, *args)
        self.assertEqual(code, 0, result)
        return result

    def commit(self, message, at=None):
        self.command("-c", "user.name=Fleet Tests", "-c", "user.email=fleet@localhost",
                     "commit", "--allow-empty", "-m", message, at=at)

    def listed(self, branch=None, **options):
        head = self.command("rev-parse", "HEAD", at=self.path)
        self.orca = FakeOrcaCli([worktree(str(self.root), "main", head, main=True),
                                 worktree(str(self.path), branch or self.branch, head)], **options)

    def cleanup(self, *args):
        return invoke("cleanup", self.tracking, self.orca, "--project", str(self.root), *args)

    def assert_kept(self, reason):
        for args in ((), ("--act",)):
            code, out, err = self.cleanup(*args)
            self.assertEqual((code, err), (1, ""))
            self.assertIn(f"keep {self.path}: ", out)
            self.assertIn(reason, out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertNotIn("terminal close", self.orca.verbs())

    def store(self):
        (self.root / "roadmap").mkdir(exist_ok=True)
        return open_project(self.root / "roadmap" / "project.sqlite3", accounts={})

    def own(self, advisor=None):
        head = self.command("rev-parse", "HEAD", at=self.path)
        with self.store() as store:
            store.own_worktree(15, "mac", str(self.path), self.branch, head)
            store.record_owned(15, "terminal", "mac", "pane-one")
            if advisor:
                store.record_owned(15, "advisor", "", str(advisor))

    def advisor(self, marked=True):
        path = self.root / "roadmap" / "tickets" / "15" / "advisor"
        path.parent.mkdir(parents=True)
        self.command("worktree", "add", "--detach", str(path), self.branch)
        if marked:
            (path / ADVISOR_MARKER).touch()
        self.own(path)
        return path

    def owned(self):
        with open_project(self.root / "roadmap" / "project.sqlite3") as store:
            return store.owned(15)

    def after_call(self, real, word, count, change):
        seen = []

        def run(*args, **options):
            reply = real(*args, **options)
            if word in args:
                seen.append(args)
                if len(seen) == count:
                    change()
            return reply

        return run
