import shutil
from unittest.mock import patch

from fleet.finish.owned import host_git, local_head
from fleet.loop.run import ownership
from fleet.orca import Orca, OrcaError
from tests.cli.cleanup_support import ClosedCleanupCase


class CleanupFinalEvidenceTest(ClosedCleanupCase):
    def closing(self, change):
        real = ownership.guarded_close

        def close(*args, **options):
            real(*args, **options)
            change()

        return patch("fleet.loop.run.ownership.guarded_close", side_effect=close)

    def publish(self):
        self.commit("Unlanded", at=self.path)
        head = self.command("rev-parse", "HEAD", at=self.path)
        self.orca.worktrees[1]["head"] = head
        self.tracking.heads[self.branch] = head
        return head

    def assert_stopped(self, out, reason, kept):
        for kind, identity in kept:
            self.assertIn(f"keep {kind} {identity}: {reason}", out)
        self.assertEqual({row.kind for row in self.owned()}, {kind for kind, _ in kept})
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_an_advisor_checkout_written_while_terminals_close(self):
        path = self.advisor()
        self.command("switch", "--detach", at=self.path)
        note = path / "finding.txt"
        with self.closing(lambda: note.write_text("finding", encoding="utf-8")):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assert_stopped(out, f"advisor {path} changed during cleanup: it has local changes",
                            [("advisor", path), ("worktree", self.path), ("local_branch", self.branch)])
        self.assertEqual(note.read_text(encoding="utf-8"), "finding")
        self.assertTrue(self.command("branch", "--list", self.branch))

    def test_keeps_a_task_checkout_written_while_terminals_close(self):
        self.own()
        note = self.path / "late.txt"
        with self.closing(lambda: note.write_text("late", encoding="utf-8")):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assert_stopped(out, f"worktree {self.path} changed during cleanup: it has local changes",
                            [("worktree", self.path), ("local_branch", self.branch)])
        self.assertEqual(note.read_text(encoding="utf-8"), "late")

    def test_keeps_a_checkout_moved_to_a_published_unlanded_head_while_terminals_close(self):
        self.own()
        moved = []
        with self.closing(lambda: moved.append(self.publish())):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assert_stopped(out, f"worktree {self.path} changed during cleanup: its head moved",
                            [("worktree", self.path), ("local_branch", self.branch)])
        self.assertEqual(self.command("rev-parse", self.branch), moved[0])

    def own_branch(self):
        head = self.command("rev-parse", "HEAD", at=self.path)
        with self.store() as store:
            store.record_owned(15, "terminal", "mac", "pane-one")
            store.record_owned(15, "local_branch", "mac", self.branch, head=head)

    def test_keeps_a_branch_moved_to_a_published_unlanded_head_before_its_deletion(self):
        self.own_branch()
        moved = []
        with (self.closing(lambda: moved.append(self.publish())),
              patch("fleet.finish.owned.host_git", side_effect=host_git) as run):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assert_stopped(out, f"local_branch {self.branch} changed during cleanup: its head moved",
                            [("local_branch", self.branch)])
        self.assertFalse(any("-d" in call.args for call in run.call_args_list))
        self.assertEqual(self.command("rev-parse", self.branch), moved[0])

    def test_never_retries_a_branch_deletion_after_its_head_moves(self):
        self.own_branch()
        moved = []

        def run(*args):
            if "-d" in args and not moved:
                moved.append(self.publish())
                return 1, "error: the branch is not fully merged"
            return host_git(*args)

        with patch("fleet.finish.owned.host_git", side_effect=run) as git:
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep local_branch {self.branch}: ", out)
        self.assertEqual(sum("-d" in call.args for call in git.call_args_list), 1)
        self.assertEqual({row.kind for row in self.owned()}, {"local_branch"})
        self.assertEqual(self.command("rev-parse", self.branch), moved[0])

    def mismatch(self):
        head = self.command("rev-parse", "HEAD", at=self.path)
        with self.store() as store:
            store.own_worktree(15, "mac", str(self.path), self.branch, "c" * 40)
            store.record_owned(15, "terminal", "mac", "pane-one")
        return head

    def test_checks_the_recorded_or_published_head_before_any_action(self):
        self.mismatch()
        before = self.owned()
        for args in ((), ("--act",)):
            code, out, err = self.cleanup(*args)
            self.assertEqual((code, err), (1, ""))
            for kind, identity in (("worktree", self.path), ("local_branch", self.branch)):
                self.assertIn(f"keep {kind} {identity}: its head is neither the recorded nor the published head", out)
            self.assertNotIn("would remove", out)
        self.assertEqual(self.owned(), before)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_removes_a_checkout_whose_head_matches_the_published_head(self):
        self.tracking.heads[self.branch] = self.mismatch()
        self.command("switch", "--detach", at=self.path)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertIn(f"removed local_branch {self.branch}", out)
        self.assertEqual(self.owned(), [])

    def test_stops_when_the_final_worktree_read_loses_or_changes_the_checkout(self):
        changes = {"unlisted": lambda: self.orca.worktrees.pop(),
                   "branch": lambda: self.orca.worktrees[1].update(branch="refs/heads/task/dashboard/other"),
                   "head": lambda: self.orca.worktrees[1].update(head="d" * 40)}
        for name, change in changes.items():
            with self.subTest(change=name):
                shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                self.listed()
                self.own()
                with self.closing(change), patch("fleet.finish.owned.host_git", side_effect=host_git) as run:
                    code, out, err = self.cleanup("--act")
                self.assertEqual((code, err), (1, ""))
                self.assertIn(f"keep worktree {self.path}: ", out)
                self.assertIn(f"keep local_branch {self.branch}: ", out)
                self.assertEqual({row.kind for row in self.owned()}, {"worktree", "local_branch"})
                self.assertFalse(any("-d" in call.args for call in run.call_args_list))
                self.assertNotIn("worktree rm", self.orca.verbs())
                self.assertTrue(self.path.is_dir())

    def test_stops_when_the_final_branch_read_changes_with_another_deletion_pending(self):
        other = "task/dashboard/second"
        self.command("branch", other, self.branch)
        head = self.command("rev-parse", self.branch)
        with self.store() as store:
            store.record_owned(15, "terminal", "mac", "pane-one")
            store.record_owned(15, "local_branch", "mac", self.branch, head=head)
            store.record_owned(15, "local_branch", "mac", other, head=head)
        reads = []

        def read(project, orca, row):
            if row.identity == self.branch and "closed" in reads:
                reads.append(row.identity)
                if reads.count(self.branch) == 2:
                    return "d" * 40
            return local_head(project, orca, row)

        with (self.closing(lambda: reads.append("closed")),
              patch("fleet.finish.owned.local_head", side_effect=read),
              patch("fleet.finish.owned.host_git", side_effect=host_git) as run):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep local_branch {other}: ", out)
        self.assertEqual(sorted(row.identity for row in self.owned()), sorted([self.branch, other]))
        self.assertFalse(any("-d" in call.args for call in run.call_args_list))
        self.assertEqual(self.command("rev-parse", other), head)

    def removing(self, effect):
        real = Orca.call

        def call(orca, *args, **options):
            if args[:2] == ("worktree", "rm"):
                effect()
            return real(orca, *args, **options)

        return patch.object(Orca, "call", autospec=True, side_effect=call)

    def test_retires_the_branch_orca_deletes_with_its_worktree_in_one_pass(self):
        self.own()

        def delete():
            self.command("worktree", "remove", "--force", str(self.path))
            self.command("branch", "-D", self.branch)

        with self.removing(delete):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertIn(f"removed local_branch {self.branch}", out)
        self.assertEqual(self.owned(), [])

    def test_stops_when_the_removal_misses_a_checkout_that_still_exists(self):
        self.own()

        def miss():
            raise OrcaError("no such worktree", code="selector_not_found")

        with self.removing(miss), patch("fleet.finish.owned.host_git", side_effect=host_git) as run:
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep worktree {self.path}: ", out)
        self.assertIn(f"keep local_branch {self.branch}: ", out)
        self.assertEqual({row.kind for row in self.owned()}, {"worktree", "local_branch"})
        self.assertFalse(any("-d" in call.args for call in run.call_args_list))
        self.assertTrue(self.path.is_dir())

    def test_stops_when_a_branch_disappears_before_its_deletion_with_another_pending(self):
        other = "task/dashboard/second"
        self.command("branch", other, self.branch)
        head = self.command("rev-parse", self.branch)
        for persistent in (False, True):
            reads = []

            def read(project, orca, row):
                if row.identity == self.branch and "closed" in reads:
                    reads.append(row.identity)
                    if reads.count(self.branch) == 2 or persistent and reads.count(self.branch) > 2:
                        return None
                return local_head(project, orca, row)

            with self.subTest(persistent=persistent):
                shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                with self.store() as store:
                    store.record_owned(15, "terminal", "mac", "pane-one")
                    store.record_owned(15, "local_branch", "mac", self.branch, head=head)
                    store.record_owned(15, "local_branch", "mac", other, head=head)
                with (self.closing(lambda: reads.append("closed")),
                      patch("fleet.finish.owned.local_head", side_effect=read),
                      patch("fleet.finish.owned.host_git", side_effect=host_git) as run):
                    code, out, err = self.cleanup("--act")
                self.assertEqual((code, err), (1, ""))
                self.assertIn(f"keep local_branch {self.branch}: local_branch {self.branch} changed during cleanup: "
                              "it disappeared", out)
                self.assertIn(f"keep local_branch {other}: ", out)
                self.assertEqual(sorted(row.identity for row in self.owned()), sorted([self.branch, other]))
                self.assertFalse(any("-d" in call.args for call in run.call_args_list))
                self.assertEqual(self.command("rev-parse", other), head)

    def test_keeps_an_advisor_checkout_switched_to_another_commit_while_terminals_close(self):
        path = self.advisor()
        self.command("switch", "--detach", at=self.path)
        with self.closing(lambda: self.command("switch", "--detach", "main", at=path)):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assert_stopped(out, f"advisor {path} changed during cleanup: its head moved",
                            [("advisor", path), ("worktree", self.path), ("local_branch", self.branch)])
        self.assertEqual(self.command("rev-parse", "HEAD", at=path), self.command("rev-parse", "main"))
