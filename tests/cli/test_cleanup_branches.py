import shutil
from unittest.mock import patch

from fleet.cli.cleanup import TrackingError, decision_issue
from fleet.finish.owned import cleanup_git
from fleet.store import LeaseSession
from tests.cli.cleanup_support import ClosedCleanupCase
from tests.cli.test_finish import REPO, pull, worktree


class ClosedBranchCleanupTest(ClosedCleanupCase):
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

    def test_lists_the_ticket_commit_count_and_action_without_changing_anything(self):
        head = self.leave_branch(commits=2)
        refs = self.command("for-each-ref")
        self.assertEqual(self.cleanup(), (
            0, f"would bundle {self.branch} of #15 to roadmap/tickets/15/branch.bundle and delete it (2 unique commits)\n", ""))
        self.assertEqual((self.command("for-each-ref"), self.remote()), (refs, head))
        self.assertFalse((self.root / "roadmap").exists())

    def test_bundles_unique_commits_before_deleting_the_remote_and_local_branch(self):
        head = self.leave_branch(commits=2)
        saved = []

        def run(root, command, *args, **options):
            if command == "push" or command == "branch" and "-D" in args:
                self.command("bundle", "verify", str(self.bundle))
                saved.append(self.command("bundle", "list-heads", str(self.bundle)))
            return cleanup_git(root, command, *args, **options)

        with (patch("fleet.finish.remote_branch.cleanup_git", side_effect=run),
              patch("fleet.finish.branches.cleanup_git", side_effect=run)):
            self.assertEqual(self.cleanup("--act"), (
                0, f"bundled {self.branch} of #15 to roadmap/tickets/15/branch.bundle and deleted it (2 unique commits)\n", ""))
        self.assertEqual(len(saved), 2)
        for heads in saved:
            self.assertIn(f"{head} refs/heads/{self.branch}", heads.splitlines())
        self.assertEqual((self.local(), self.remote()), ("", ""))
        self.assertEqual([path.name for path in self.bundle.parent.iterdir()], ["branch.bundle"])
        self.command("fetch", str(self.bundle), f"refs/heads/{self.branch}:refs/heads/restored")
        self.assertEqual(self.local("restored"), head)
        self.assertEqual(self.cleanup("--act"), (0, "", ""))

    def test_deletes_a_branch_without_unique_commits_and_writes_no_bundle(self):
        self.leave_branch()
        self.assertEqual(self.cleanup(), (0, f"would delete {self.branch} of #15 (0 unique commits)\n", ""))
        self.assertEqual(self.cleanup("--act"), (0, f"deleted {self.branch} of #15 (0 unique commits)\n", ""))
        self.assertEqual((self.local(), self.remote()), ("", ""))
        self.assertFalse((self.root / "roadmap").exists())

    def test_bundles_a_branch_that_exists_only_on_github(self):
        head = self.leave_branch(commits=1, local=False)
        self.assertEqual(self.cleanup("--act")[0], 0)
        self.assertIn(head, self.command("bundle", "list-heads", str(self.bundle)))
        self.assertEqual(self.remote(), "")

    def test_bundles_both_heads_when_the_local_branch_differs(self):
        published = self.leave_branch(commits=1)
        self.command("switch", self.branch)
        self.commit("Unpublished")
        local = self.command("rev-parse", "HEAD")
        self.command("switch", "main")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn("(2 unique commits)", out)
        heads = self.command("bundle", "list-heads", str(self.bundle))
        self.assertIn(local, heads)
        self.assertIn(published, heads)
        self.assertEqual((self.local(), self.remote()), ("", ""))

    def test_keeps_a_bundle_already_written_for_another_head(self):
        self.leave_branch(commits=1)
        self.assertEqual(self.cleanup("--act")[0], 0)
        first = self.bundle.read_bytes()
        self.command("switch", "-c", self.branch)
        self.commit("Second attempt")
        self.command("switch", "main")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn("roadmap/tickets/15/branch-2.bundle", out)
        self.assertEqual(self.bundle.read_bytes(), first)
        self.assertEqual(self.local(), "")

    def test_keeps_the_branch_of_an_open_pull_request(self):
        self.leave_branch(commits=1)
        request = pull(merged=False)
        self.tracking.pull = request | {"state": "open", "head": request["head"] | {"ref": self.branch}}
        self.assert_branch_kept("it has an open pull request")

    def test_keeps_a_branch_with_a_live_lease(self):
        self.leave_branch(commits=1)
        self.tracking.lease = True
        self.assert_branch_kept("#15 is open or has a live lease")
        self.tracking.lease = False
        with self.store() as store:
            coder = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/sol/medium", "normal")
            store.open_lease(15, "coder", repository=REPO, stage="Coding", session=coder)
        self.assert_branch_kept("#15 is open or has a live lease")

    def test_keeps_a_branch_checked_out_in_a_worktree(self):
        self.leave_branch(commits=1)
        self.command("worktree", "add", str(self.path), self.branch)
        self.assert_branch_kept(f"it is checked out at {self.path}")

    def test_keeps_a_branch_orca_lists_in_a_worktree(self):
        head = self.leave_branch(commits=1)
        self.command("worktree", "add", "--detach", str(self.path), "main")
        self.orca.worktrees.append(worktree(str(self.path), self.branch, head) | {"projectId": "github:Team/Project"})
        with patch("fleet.cli.cleanup.clean_closed", return_value=[]):
            self.assert_branch_kept(f"it is checked out at {self.path}")

    def test_keeps_a_branch_another_open_ticket_names(self):
        self.leave_branch(commits=1)
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        self.assert_branch_kept("#16 claims it and is open or has a live lease")

    def test_keeps_a_branch_of_a_ticket_that_merged_through_another_branch(self):
        self.leave_branch(commits=1)
        self.tracking.pull = pull()
        self.assert_branch_kept("#15 has a merged pull request")

    def test_keeps_a_branch_of_a_ticket_reopened_while_the_bundle_is_written(self):
        head = self.leave_branch(commits=1)

        def run(root, command, *args, **options):
            if command == "bundle":
                self.tracking.states[15] = "open"
            return cleanup_git(root, command, *args, **options)

        with patch("fleet.finish.branches.cleanup_git", side_effect=run):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0)
        self.assertIn("#15 is open or has a live lease", out)
        self.assertEqual((self.local(), self.remote()), (head, head))

    def test_leaves_branches_without_a_closed_ticket_and_protected_branches(self):
        self.leave_branch()
        for branch in ("feature/15", "task/unknown/lane", "task/99"):
            self.command("branch", branch)
        self.tracking.states[15] = "open"
        self.assertEqual(self.cleanup("--act"), (0, "", ""))
        config = self.root / "fleet.toml"
        config.write_text(config.read_text().replace('staging_branch = "main"', f'staging_branch = "{self.branch}"'))
        self.tracking.states[15] = "closed"
        self.assertEqual(self.cleanup("--act"), (0, "", ""))
        self.assertTrue(self.local() and self.remote())

    def test_branch_filter_leaves_the_other_branches(self):
        self.leave_branch()
        self.command("branch", "task/15")
        code, out, _ = self.cleanup("--act", "--branch", "task/15")
        self.assertEqual((code, out), (0, "deleted task/15 of #15 (0 unique commits)\n"))
        self.assertTrue(self.local() and self.remote())

    def test_a_failed_bundle_write_or_verify_keeps_the_branch(self):
        head = self.leave_branch(commits=1)
        for step in ("create", "verify"):
            def run(root, command, *args, step=step, **options):
                if command == "bundle" and args[0] == step:
                    return 1, f"{step} refused"
                return cleanup_git(root, command, *args, **options)

            with self.subTest(step=step), patch("fleet.finish.branches.cleanup_git", side_effect=run):
                code, out, err = self.cleanup("--act")
                self.assertEqual((code, err), (1, ""))
                self.assertIn(f"keep branch {self.branch}: ", out)
                self.assertIn(f"{step} refused", out)
                self.assertEqual((self.local(), self.remote()), (head, head))
                self.assertEqual(list(self.bundle.parent.iterdir()), [])

    def test_a_bundle_without_the_branch_head_keeps_the_branch(self):
        head = self.leave_branch(commits=1)

        def run(root, command, *args, **options):
            if command == "bundle" and args[0] == "list-heads":
                return 0, f"{'d' * 40} refs/heads/{self.branch}"
            return cleanup_git(root, command, *args, **options)

        with patch("fleet.finish.branches.cleanup_git", side_effect=run):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("does not list", out)
        self.assertEqual((self.local(), self.remote()), (head, head))

    def test_an_unwritable_ticket_folder_keeps_the_branch(self):
        self.leave_branch(commits=1)
        self.bundle.parent.parent.mkdir(parents=True)
        self.bundle.parent.write_text("not a folder", encoding="utf-8")
        head = self.local()
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep branch {self.branch}: ", out)
        self.assertEqual((self.local(), self.remote()), (head, head))

    def test_keeps_the_local_branch_when_github_refuses_the_deletion(self):
        head = self.leave_branch(commits=1)
        self.command("config", "receive.denyDeletes", "true", at=self.root.parent / "remote")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("remote branch cleanup failed", out)
        self.assertEqual((self.local(), self.remote()), (head, head))
        self.command("config", "receive.denyDeletes", "false", at=self.root.parent / "remote")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertEqual([path.name for path in self.bundle.parent.iterdir()], ["branch.bundle"])

    def record(self, host="mac", branch=None):
        with self.store() as store:
            store.own_worktree(15, host, str(self.path), branch or self.branch, self.command("rev-parse", "main"))
            store.record_owned(15, "remote_branch", "", branch or self.branch)

    def test_forgets_the_ledger_rows_of_an_unlanded_branch_it_deletes(self):
        head = self.leave_branch(commits=1)
        with self.store() as store:
            store.own_worktree(15, "mac", str(self.path), self.branch, head)
            store.record_owned(15, "remote_branch", "", self.branch)
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertTrue(self.bundle.is_file())
        self.assertEqual(self.owned(), [])

    def test_forgets_rows_whose_branch_and_worktree_are_gone(self):
        self.leave_branch(remote=False, local=False)
        self.tracking.pull = pull()
        with self.store() as store:
            store.record_owned(15, "remote_branch", "", self.branch)
        self.assertEqual(self.cleanup(), (0, f"would forget remote_branch {self.branch} of #15: it is gone\n", ""))
        self.assertEqual(len(self.owned()), 1)
        self.assertEqual(self.cleanup("--act"), (0, f"forgot remote_branch {self.branch} of #15: it is gone\n", ""))
        self.assertEqual(self.owned(), [])

    def test_a_failed_remote_read_is_not_absence(self):
        self.leave_branch(remote=False, local=False)
        with self.store() as store:
            store.record_owned(15, "remote_branch", "", self.branch)
        shutil.rmtree(self.root.parent / "remote")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("remote branch proof failed", out)
        self.assertEqual(len(self.owned()), 1)

    def test_keeps_rows_and_branches_recorded_on_another_host(self):
        self.leave_branch(commits=1)
        self.record(host="other")
        head = self.local()
        before = self.owned()
        code, out, _ = self.cleanup("--act")
        self.assertIn("host other records it", out)
        self.assertEqual((self.local(), self.remote()), (head, head))
        self.assertEqual(self.owned(), before)

    def test_one_failed_ticket_read_keeps_only_its_branch(self):
        self.leave_branch()
        self.command("branch", "task/16")
        self.tracking.states[16] = "closed"

        def read(tracking, repo, number):
            if number == 15:
                raise TrackingError("tracking API unavailable")
            return decision_issue(tracking, repo, number)

        with patch("fleet.cli.cleanup.decision_issue", side_effect=read):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep branch {self.branch}: tracking API unavailable", out)
        self.assertIn("deleted task/16 of #16", out)
        self.assertTrue(self.local() and self.remote())
