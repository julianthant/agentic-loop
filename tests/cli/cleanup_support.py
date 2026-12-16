import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.finish.owned import cleanup_git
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


class ClosedBranchCase(ClosedCleanupCase):
    def setUp(self):
        super().setUp()
        self.bundle = self.root / "roadmap" / "tickets" / "15" / "branch.bundle"

    def leave_branch(self, *, commits=0, remote=True, local=True):
        for number in range(commits):
            self.commit(f"Unique {number}", at=self.path)
        head = self.command("rev-parse", "HEAD", at=self.path)
        if remote:
            self.command("push", "origin", self.branch)
            self.command("update-ref", "-d", f"refs/remotes/origin/{self.branch}")
            self.tracking.heads[self.branch] = head
        self.command("worktree", "remove", "--force", str(self.path))
        self.orca.worktrees = self.orca.worktrees[:1]
        if not local:
            self.command("branch", "-D", self.branch)
        return head

    def local(self, branch=None):
        return self.command("for-each-ref", "--format=%(objectname)", f"refs/heads/{branch or self.branch}")

    def remote(self, branch=None):
        return self.command("ls-remote", "origin", f"refs/heads/{branch or self.branch}").partition("\t")[0]

    def assert_branch_kept(self, reason, *, code=0, head=None):
        head = head or self.local()
        for args in ((), ("--act",)):
            with self.subTest(args=args):
                result, out, err = self.cleanup(*args)
                self.assertEqual((result, err), (code, ""), out)
                self.assertIn(f"keep branch {self.branch}", out)
                self.assertIn(reason, out)
                self.assertEqual((self.local(), self.remote()), (head, head))
        self.assertFalse(self.bundle.exists())

    def before(self, word, change, module="branches"):
        done = []

        def run(root, command, *args, **options):
            if command == word and not done:
                done.append(command)
                change()
            return cleanup_git(root, command, *args, **options)

        return patch(f"fleet.finish.{module}.cleanup_git", side_effect=run)
