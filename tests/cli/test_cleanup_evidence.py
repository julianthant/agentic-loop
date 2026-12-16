import shutil
from contextlib import contextmanager
from unittest.mock import patch

from fleet.cli.cleanup import decision_issue
from fleet.finish.owned import cleanup_git, host_git
from fleet.loop.run import ownership
from fleet.orca import Orca
from fleet.orca.advisor import ADVISOR_MARKER
from fleet.store import LeaseSession, open_project
from tests.cli.cleanup_support import ClosedCleanupCase
from tests.cli.test_finish import REPO


class CleanupEvidenceTest(ClosedCleanupCase):
    def own(self, advisor=None):
        head = self.command("rev-parse", "HEAD", at=self.path)
        with self.store() as store:
            store.own_worktree(15, "mac", str(self.path), self.branch, head)
            store.record_owned(15, "terminal", "mac", "pane-one")
            if advisor:
                store.record_owned(15, "advisor", "", str(advisor))

    def owned(self):
        with open_project(self.root / "roadmap" / "project.sqlite3") as store:
            return store.owned(15)

    def assert_ledger_kept(self, reason):
        before = self.owned()
        for args in ((), ("--act",)):
            code, out, err = self.cleanup(*args)
            self.assertEqual((code, out, err), (1, f"{reason}\n", ""))
        self.assertEqual(self.owned(), before)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertNotIn("terminal close", self.orca.verbs())

    def test_a_failed_issue_read_never_proves_ownership(self):
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        failed = {"error": "TimeoutError", "data": [{"number": 15, "state": "closed"}]}
        self.tracking.snapshots = [failed, {}, failed]
        with patch("fleet.cli.cleanup.sleep") as sleep:
            self.assert_kept(f"#16 names {self.branch}")
            self.assertEqual(sleep.call_count, 2)
            self.own()
            self.tracking.snapshots = [failed, {}, failed]
            self.assert_ledger_kept("keep owned resources for #15: #16 claims its branch or checkout and is open or has a live lease")
            self.assertEqual(sleep.call_count, 4)

    def test_keeps_everything_while_issue_reads_keep_failing(self):
        now = [0]
        self.tracking.snapshots = [{"error": "TimeoutError"}] * 400
        with (patch("fleet.cli.cleanup.clock", lambda: now[0]),
              patch("fleet.cli.cleanup.sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))):
            self.assert_kept("tracking has no issue list read since this check")
            self.own()
            self.assert_ledger_kept("keep owned resources for #15: tracking has no issue list read since this check")

    def share_checkout(self, state, host="mac"):
        self.own()
        self.tracking.states[16] = state
        self.tracking.rows = {16: {"body": "Branch: `task/dashboard/elsewhere`"}}
        with self.store() as store:
            store.own_worktree(16, host, str(self.path), "task/dashboard/open-work")

    def assert_shared_checkout_kept(self):
        with open_project(self.root / "roadmap" / "project.sqlite3") as store:
            before = store.owned(16)
        self.assert_ledger_kept("keep owned resources for #15: #16 claims its branch or checkout "
                                "and is open or has a live lease")
        with open_project(self.root / "roadmap" / "project.sqlite3") as store:
            self.assertEqual(store.owned(16), before)

    def test_keeps_a_checkout_an_open_ticket_records_on_another_branch(self):
        self.share_checkout("open")
        self.assert_shared_checkout_kept()

    def test_keeps_a_checkout_a_leased_closed_ticket_records_on_another_branch(self):
        self.share_checkout("closed")
        self.tracking.states[17] = "open"
        with self.store() as store:
            store.record_owned(17, "remote_branch", "", "task/dashboard/open-work")
            coder = LeaseSession("ctx_one", "pane-two", "mac", "", "codex/sol/medium", "normal")
            store.open_lease(16, "coder", repository=REPO, stage="Coding", session=coder)
        self.assert_shared_checkout_kept()

    def test_keeps_a_checkout_an_open_ticket_records_after_discovery(self):
        for args in ((), ("--act",)):
            with self.subTest(args=args):
                self.own()
                with self.store() as store:
                    for row in store.owned(16):
                        store.forget_owned(row)
                before = self.owned()

                def claim(tracking, repo, number):
                    issue = decision_issue(tracking, repo, number)
                    self.tracking.states[16] = "open"
                    with self.store() as store:
                        store.own_worktree(16, "mac", str(self.path), "task/dashboard/open-work")
                    return issue

                with patch("fleet.cli.cleanup.decision_issue", side_effect=claim):
                    code, out, err = self.cleanup(*args)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("#16 claims its branch or checkout and is open or has a live lease", out)
                self.assertEqual(self.owned(), before)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_removes_a_checkout_whose_path_an_open_ticket_records_on_another_host(self):
        self.share_checkout("open", host="other")
        self.command("switch", "--detach", at=self.path)
        code, out, err = self.cleanup()
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"would remove worktree {self.path}", out)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertIn("terminal close", self.orca.verbs())
        self.assertEqual(self.owned(), [])
        with self.store() as store:
            self.assertEqual(len(store.owned(16)), 2)

    def claim(self):
        self.tracking.states[16] = "open"
        with self.store() as store:
            store.own_worktree(16, "mac", str(self.path), "task/dashboard/open-work")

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

    def test_keeps_everything_when_ownership_changes_during_the_last_status_check(self):
        def grow():
            with self.store() as store:
                store.record_owned(15, "terminal", "mac", "pane-two")

        def lease():
            with self.store() as store:
                coder = LeaseSession("ctx_one", "pane-two", "mac", "", "codex/sol/medium", "normal")
                store.open_lease(15, "coder", repository=REPO, stage="Coding", session=coder)

        for change in (self.claim, grow, lease):
            for args in ((), ("--act",)):
                with self.subTest(change=change.__name__, args=args):
                    shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                    self.own()
                    before = self.owned()
                    with patch("fleet.finish.owned.host_git", side_effect=self.after_call(host_git, "status", 2, change)):
                        code, out, err = self.cleanup(*args)
                    self.assertEqual((code, err), (1, ""))
                    self.assertEqual(out, "keep owned resources for #15: its ownership or leases changed during the check\n")
                    self.assertEqual(self.owned()[:len(before)], before)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_an_unrecorded_checkout_claimed_during_the_last_status_check(self):
        for args in ((), ("--act",)):
            with self.subTest(args=args):
                shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                with patch("fleet.finish.cleanup.cleanup_git", side_effect=self.after_call(cleanup_git, "status", 2, self.claim)):
                    code, out, err = self.cleanup(*args)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("the project ledger records it for #16", out)
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_the_checkout_when_it_is_claimed_while_terminals_close(self):
        self.own()
        with patch("fleet.loop.run.ownership.guarded_close", side_effect=lambda *args, **options: self.claim()):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep worktree {self.path}: its ownership changed during cleanup", out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual([row.kind for row in self.owned()], ["worktree", "local_branch"])

    def test_keeps_a_checkout_claimed_during_the_final_worktree_read(self):
        head = self.command("rev-parse", "HEAD", at=self.path)
        with self.store() as store:
            store.record_owned(15, "worktree", "mac", str(self.path), self.branch, head)
        before = self.owned()
        real = Orca.call
        with patch.object(Orca, "call", autospec=True, side_effect=self.after_call(real, "show", 3, self.claim)):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(out, f"keep worktree {self.path}: its ownership changed during cleanup\n")
        self.assertEqual(self.orca.verbs().count("worktree show"), 3)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual(self.owned(), before)

    def test_keeps_a_checkout_transferred_during_the_final_worktree_read(self):
        head = self.command("rev-parse", "HEAD", at=self.path)
        with self.store() as store:
            store.record_owned(15, "worktree", "mac", str(self.path), self.branch, head)

        def transfer():
            with self.store() as store:
                for row in store.owned(15):
                    store.forget_owned(row)
            self.claim()

        with patch.object(Orca, "call", autospec=True, side_effect=self.after_call(Orca.call, "show", 3, transfer)):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(out, f"keep worktree {self.path}: its ownership changed during cleanup\n")
        self.assertNotIn("worktree rm", self.orca.verbs())
        with self.store() as store:
            self.assertEqual([(row.kind, row.identity) for row in store.owned(16)],
                             [("worktree", str(self.path)), ("local_branch", "task/dashboard/open-work")])

    def test_stops_when_a_row_it_did_not_retire_disappears(self):
        self.own()

        def drop():
            with self.store() as store:
                store.forget_owned(next(row for row in store.owned(15) if row.kind == "local_branch"))

        with patch.object(Orca, "call", autospec=True, side_effect=self.after_call(Orca.call, "show", 3, drop)):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep worktree {self.path}: its ownership changed during cleanup", out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual([row.kind for row in self.owned()], ["worktree"])

    def test_never_forgets_a_row_that_replaced_the_one_it_removed(self):
        self.own()

        def replace():
            with self.store() as store:
                store.forget_owned(next(row for row in store.owned(15) if row.kind == "worktree"))
                store.record_owned(15, "worktree", "mac", str(self.path), "task/dashboard/next")

        with patch.object(Orca, "call", autospec=True, side_effect=self.after_call(Orca.call, "rm", 1, replace)):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep local_branch {self.branch}: its ownership changed during cleanup", out)
        self.assertEqual({(row.kind, row.detail or row.identity) for row in self.owned()},
                         {("worktree", "task/dashboard/next"), ("local_branch", self.branch)})

    def test_keeps_every_resource_when_the_checkout_is_claimed_during_terminal_admission(self):
        self.own()
        before, real = self.owned(), ownership.action_guard

        @contextmanager
        def admitted(*args):
            with real(*args):
                self.claim()
                yield

        with patch("fleet.loop.run.ownership.action_guard", admitted):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("keep terminal pane-one: its ownership changed during cleanup", out)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual(self.owned(), before)

    def test_keeps_a_branch_claimed_during_its_final_read_or_a_failed_deletion(self):
        head = self.command("rev-parse", "HEAD", at=self.path)

        def claim():
            self.tracking.states[16] = "open"
            with self.store() as store:
                store.record_owned(16, "remote_branch", "", self.branch)

        for word, count, deletions in (("rev-parse", 3, 0), ("-d", 1, 1)):
            with self.subTest(word=word):
                shutil.rmtree(self.root / "roadmap", ignore_errors=True)
                with self.store() as store:
                    store.record_owned(15, "local_branch", "mac", self.branch, head=head)
                before = self.owned()
                with patch("fleet.finish.owned.host_git",
                           side_effect=self.after_call(host_git, word, count, claim)) as run:
                    code, out, err = self.cleanup("--act")
                self.assertEqual((code, err), (1, ""))
                self.assertEqual(out, f"keep local_branch {self.branch}: its ownership changed during cleanup\n")
                self.assertEqual(sum("-d" in call.args for call in run.call_args_list), deletions)
                self.assertEqual(self.owned(), before)
                self.assertEqual(self.command("rev-parse", self.branch), head)

    def test_looks_up_a_checkout_owner_the_issue_list_omits(self):
        self.share_checkout("open")
        listed = {"data": [{"number": 15, "state": "closed"}]}
        self.tracking.snapshots = [listed, listed]
        self.assert_shared_checkout_kept()

    def test_keeps_every_resource_of_an_unlisted_checkout_it_cannot_inspect(self):
        self.own()
        self.orca.worktrees = []
        with patch("fleet.finish.owned.os") as system:
            system.lstat.side_effect = PermissionError("permission denied")
            self.assert_ledger_kept(f"keep worktree {self.branch}: permission denied")

    def advisor(self, marked=True):
        path = self.root / "roadmap" / "tickets" / "15" / "advisor"
        path.parent.mkdir(parents=True)
        self.command("worktree", "add", "--detach", str(path), self.branch)
        if marked:
            (path / ADVISOR_MARKER).touch()
        self.own(path)
        return path

    def test_keeps_every_resource_beside_a_dirty_advisor_checkout(self):
        path = self.advisor()
        (path / "notes.txt").write_text("finding", encoding="utf-8")
        self.assert_ledger_kept(f"keep advisor {path}: it has local changes")
        self.command("add", "notes.txt", at=path)
        self.assert_ledger_kept(f"keep advisor {path}: it has local changes")
        self.assertTrue((path / "notes.txt").is_file())

    def test_keeps_every_resource_beside_an_advisor_commit_on_no_branch(self):
        path = self.advisor()
        self.commit("Finding", at=path)
        self.assert_ledger_kept(f"keep advisor {path}: it has commits on no branch")

    def test_keeps_every_resource_beside_an_unmarked_or_unreadable_advisor_checkout(self):
        path = self.advisor(marked=False)
        self.assert_ledger_kept(f"keep advisor {path}: it is not marked for this advisor")
        (path / ADVISOR_MARKER).touch()
        (path / ".git").write_text("gitdir: /missing\n", encoding="utf-8")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep advisor {path}: cannot read local changes", out)
        self.assertNotIn("terminal close", self.orca.verbs())

    def test_removes_an_advisor_checkout_that_holds_only_the_marker(self):
        path = self.advisor()
        self.command("switch", "--detach", at=self.path)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn(f"removed advisor {path}", out)
        self.assertFalse(path.exists())
        self.assertIn("terminal close", self.orca.verbs())
        self.assertEqual(self.owned(), [])
