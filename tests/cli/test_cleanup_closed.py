import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.store import open_project
from tests.cli.test_finish import REPO, FakeOrcaCli, FakeTracking, invoke, pull, worktree
from tests.config import write_workflows


class ClosedWithoutPullCleanupTest(unittest.TestCase):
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
        self.assertEqual(set(self.orca.verbs()), {"worktree list"})

    def assert_ignored(self):
        self.assertEqual(self.cleanup("--act"), (0, "", ""))
        self.assertEqual(self.orca.verbs(), ["worktree list"])

    def test_removes_a_clean_worktree_behind_the_base_and_leaves_its_terminals_to_orca(self):
        self.assertEqual(self.cleanup(), (0, f"would remove {self.path} and branch {self.branch}\n", ""))
        self.assertEqual(self.orca.verbs(), ["worktree list"])
        self.assertEqual(self.cleanup("--act"), (0, f"removed {self.path} and branch {self.branch}\n", ""))
        self.assertEqual(self.orca.calls[-1][1:6],
                         ["worktree", "rm", "--worktree", f"path:{self.path}", "--delete-branch"])
        self.assertNotIn("--force", self.orca.calls[-1])
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertEqual(self.cleanup("--act"), (0, "", ""))

    def test_finds_the_ticket_of_a_numbered_branch(self):
        self.command("branch", "-m", "task/15", at=self.path)
        self.tracking.titles = {}
        self.listed("task/15")
        self.assertEqual(self.cleanup("--act"), (0, f"removed {self.path} and branch task/15\n", ""))

    def test_keeps_unique_commits_even_when_they_are_published(self):
        self.commit("Unique", at=self.path)
        self.tracking.heads = {self.branch: self.command("rev-parse", "HEAD", at=self.path)}
        self.listed()
        self.assert_kept("1 commit beyond origin/main")

    def test_keeps_a_branch_commit_that_a_detached_head_hides(self):
        self.commit("Unique", at=self.path)
        self.command("checkout", "--detach", "HEAD~1", at=self.path)
        self.assert_kept("1 commit beyond origin/main")

    def test_keeps_local_changes(self):
        (self.path / "notes.txt").write_text("draft", encoding="utf-8")
        self.assert_kept("local changes")

    def test_keeps_a_worktree_git_cannot_read(self):
        (self.path / ".git").write_text("gitdir: /missing\n", encoding="utf-8")
        self.assert_kept("cannot compare")

    def test_reports_a_removal_orca_refuses(self):
        self.listed(refuse_rm="a terminal is still running")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep {self.path}: ", out)
        self.assertIn("a terminal is still running", out)

    def test_leaves_the_worktree_of_an_open_ticket(self):
        self.tracking.states[15] = "open"
        self.assert_ignored()

    def test_leaves_the_worktree_of_a_ticket_with_a_live_lease(self):
        self.tracking.lease = True
        self.assert_ignored()

    def test_leaves_a_worktree_whose_title_matches_two_tickets(self):
        self.tracking.states[16] = "open"
        self.tracking.titles[16] = "dashboard / ux-audit: audit it again"
        self.assert_ignored()

    def test_leaves_the_branch_of_an_open_pull_request(self):
        request = pull(merged=False)
        self.tracking.pull = request | {"state": "open", "head": request["head"] | {"ref": self.branch}}
        self.assert_ignored()

    def test_leaves_a_worktree_the_ledger_records_for_an_open_ticket(self):
        self.tracking.states[16] = "open"
        (self.root / "roadmap").mkdir()
        with open_project(self.root / "roadmap" / "project.sqlite3", accounts={}) as store:
            store.own_worktree(16, "mac", str(self.path), self.branch)
        self.assert_ignored()

    def test_one_failed_ticket_read_keeps_only_its_worktree(self):
        other = self.path.parent / "other"
        self.command("worktree", "add", "-b", "task/15", str(other), "main")
        self.orca.worktrees.append(worktree(str(other), "task/15"))
        self.tracking.fail_lookup = "dashboard / ux-audit:"
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep {self.path}: tracking API unavailable", out)
        self.assertIn(f"removed {other} and branch task/15", out)
