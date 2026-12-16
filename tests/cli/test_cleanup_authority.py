import shutil
from unittest.mock import patch

from fleet.cli.cleanup import decision_issue
from fleet.finish.owned import ledger_owners
from fleet.orca import Orca
from fleet.store import StoreError
from fleet.store.owned import OwnedResources
from tests.cli.cleanup_support import ClosedCleanupCase
from tests.cli.test_finish import pull, worktree

CHANGED = "keep owned resources for #15: its ownership or leases changed during the check\n"


class CleanupAuthorityTest(ClosedCleanupCase):
    def forget(self, kind):
        with self.store() as store:
            store.forget_owned(next(row for row in store.owned(15) if row.kind == kind))

    def test_keeps_a_row_that_replaces_the_removed_one_just_before_the_delete(self):
        self.own()
        real = OwnedResources.retire_owned

        def retire(store, row):
            if row.kind == "worktree":
                self.forget("worktree")
                with self.store() as other:
                    other.record_owned(15, "worktree", "mac", str(self.path), self.branch, "c" * 40)
            return real(store, row)

        with patch.object(OwnedResources, "retire_owned", autospec=True, side_effect=retire):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"removed worktree {self.path}, but its ownership changed during cleanup", out)
        self.assertIn(f"keep local_branch {self.branch}: its ownership changed during cleanup", out)
        self.assertEqual({(row.kind, row.head) for row in self.owned()},
                         {("worktree", "c" * 40), ("local_branch", self.command("rev-parse", self.branch))})

    def test_stops_when_the_row_disappears_during_the_removal(self):
        self.own()
        with patch.object(Orca, "call", autospec=True,
                          side_effect=self.after_call(Orca.call, "rm", 1, lambda: self.forget("worktree"))):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep local_branch {self.branch}: its ownership changed during cleanup", out)
        self.assertEqual([row.kind for row in self.owned()], ["local_branch"])
        self.assertTrue(self.command("branch", "--list", self.branch))

    def test_keeps_everything_when_the_ticket_gains_a_checkout_during_the_issue_read(self):
        other, branch = self.path.parent / "next", "task/dashboard/next"
        self.command("worktree", "add", "-b", branch, str(other), "main")
        head = self.command("rev-parse", "HEAD", at=other)
        self.orca.worktrees.append(worktree(str(other), branch, head))
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{branch}`"}}

        def gain(tracking, repo, number):
            issue = decision_issue(tracking, repo, number)
            with self.store() as store:
                store.own_worktree(15, "mac", str(other), branch, head)
            return issue

        for args in ((), ("--act",), ("--act", "--branch", self.branch)):
            with self.subTest(args=args), patch("fleet.cli.cleanup.decision_issue", side_effect=gain):
                shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                self.own()
                self.assertEqual(self.cleanup(*args), (1, CHANGED, ""))
                self.assertEqual(len(self.owned()), 5)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_everything_when_a_pull_request_opens_during_the_issue_read(self):
        self.own()
        before, request = self.owned(), pull(merged=False)

        def propose(tracking, repo, number):
            issue = decision_issue(tracking, repo, number)
            self.tracking.pull = request | {"state": "open", "head": request["head"] | {"ref": self.branch}}
            return issue

        with patch("fleet.cli.cleanup.decision_issue", side_effect=propose):
            self.assertEqual(self.cleanup("--act"), (
                1, "keep owned resources for #15: its branch has an open or merged pull request\n", ""))
        self.assertEqual(self.owned(), before)
        self.assertNotIn("terminal close", self.orca.verbs())

    def test_one_failed_confirmation_stops_every_later_removal(self):
        self.own()
        with self.store() as store:
            store.record_owned(15, "terminal", "mac", "pane-two")
        before = self.owned()
        for failing in (3, 4):
            calls = []

            def read(*args):
                calls.append(args)
                if len(calls) == failing:
                    raise StoreError("ledger busy")
                return ledger_owners(*args)

            with self.subTest(failing=failing), patch("fleet.finish.owned.ledger_owners", side_effect=read):
                code, out, err = self.cleanup("--act")
                self.assertEqual((code, err), (1, ""))
                for kind, identity in (("terminal", "pane-one"), ("terminal", "pane-two"),
                                       ("worktree", self.path), ("local_branch", self.branch)):
                    self.assertIn(f"keep {kind} {identity}: cannot recheck its ownership: ledger busy", out)
                self.assertEqual(len(calls), failing)
                self.assertEqual(self.owned(), before)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())
