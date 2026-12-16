import shutil
from unittest.mock import Mock, patch

from fleet.cli.cleanup import TrackingError, decision_issue
from fleet.finish.owned import cleanup_git
from fleet.loop.run.closed_resources import cleanup_flags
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
            if command == "push":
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

    def before(self, word, change):
        done = []

        def run(root, command, *args, **options):
            if command == word and not done:
                done.append(command)
                change()
            return cleanup_git(root, command, *args, **options)

        return patch("fleet.finish.branches.cleanup_git", side_effect=run)

    def test_repeats_every_check_after_the_bundle_is_written(self):
        head = self.leave_branch(commits=1)
        request = pull()

        def share_lease():
            with self.store() as store:
                store.record_owned(16, "remote_branch", "", self.branch)
                coder = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/sol/medium", "normal")
                store.open_lease(16, "coder", repository=REPO, stage="Coding", session=coder)

        changes = {
            "#15 is open or has a live lease": lambda: self.tracking.states.update({15: "open"}),
            "#16 claims it and is open or has a live lease": lambda: (
                self.tracking.states.update({16: "open"}),
                self.tracking.rows.update({16: {"body": f"Branch: `{self.branch}`"}})),
            "#16 claims it and is open or has a live lease ": share_lease,
            "#15 has a merged pull request": lambda: setattr(self.tracking, "pull", request),
            "it has a merged pull request": lambda: setattr(
                self.tracking, "pull", request | {"head": request["head"] | {"ref": self.branch}}),
        }
        for reason, change in changes.items():
            with self.subTest(reason=reason):
                shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                self.tracking.states, self.tracking.rows, self.tracking.pull = {15: "closed", 16: "closed"}, {}, {}
                with self.before("bundle", change):
                    code, out, err = self.cleanup("--act")
                self.assertEqual((code, err), (0, ""), out)
                self.assertIn(f"keep branch {self.branch} of #15: {reason.strip()}", out)
                self.assertTrue(self.bundle.is_file())
                self.assertEqual((self.local(), self.remote()), (head, head))

    def test_keeps_a_local_branch_that_moves_at_its_deletion(self):
        self.leave_branch(commits=1)
        moved = self.command("-c", "user.name=Fleet Tests", "-c", "user.email=fleet@localhost",
                             "commit-tree", f"{self.branch}^{{tree}}", "-p", self.branch, "-m", "Late")
        with self.before("push", lambda: self.command("update-ref", f"refs/heads/{self.branch}", moved)):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("local branch cleanup failed", out)
        self.assertEqual(self.local(), moved)

    def test_keeps_a_local_branch_checked_out_at_its_deletion(self):
        head = self.leave_branch(commits=1)
        with self.before("push", lambda: self.command("worktree", "add", str(self.path), self.branch)):
            code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("local branch cleanup failed", out)
        self.assertEqual(self.local(), head)

    def test_bundles_a_commit_only_the_stale_tracking_base_contains(self):
        head = self.leave_branch(commits=1)
        self.command("update-ref", "refs/remotes/origin/main", head)
        self.assertIn("(1 unique commit)", self.cleanup()[1])
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 0, out)
        self.assertIn(f"{head} refs/heads/{self.branch}", self.command("bundle", "list-heads", str(self.bundle)))
        self.assertEqual((self.local(), self.remote()), ("", ""))

    def test_keeps_the_branch_when_the_current_base_cannot_be_confirmed(self):
        self.leave_branch(commits=1)
        self.command("update-ref", "-d", "refs/heads/main", at=self.root.parent / "remote")
        self.assert_branch_kept("cannot confirm origin/main", code=1)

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

    def test_forgets_a_missing_remote_while_keeping_a_mismatched_local_branch(self):
        head = self.leave_branch(commits=1, remote=False)
        self.tracking.pull = pull()
        with self.store() as store:
            store.record_owned(15, "remote_branch", "", self.branch)
            for now in range(3):
                store.attempt_cleanup(15, "normal", now)
            reasons = {(REPO, 15): {row: "still recorded" for row in store.owned(15)}}
            jobs = Mock(state=Mock(return_value=None))
            self.assertEqual(len(cleanup_flags(store, REPO, {}, {}, jobs, reasons)[0]), 1)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"forgot remote_branch {self.branch} of #15: it is gone\n"
                              f"keep branch {self.branch} of #15: #15 has a merged pull request\n")
        self.assertEqual(self.local(), head)
        self.assertEqual(self.owned(), [])
        with self.store() as store:
            self.assertEqual(cleanup_flags(store, REPO, {}, {}, jobs, reasons), ([], []))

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
        with self.store() as store:
            store.own_worktree(15, "other", str(self.path), self.branch)
            store.record_owned(15, "remote_branch", "", self.branch)
        head = self.local()
        before = self.owned()
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn("host other is unavailable", out)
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
