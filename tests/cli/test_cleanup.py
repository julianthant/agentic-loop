import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.github.checkout import git
from fleet.store import LeaseSession, open_project
from tests.cli.test_finish import HEAD, REPO, FakeOrcaCli, FakeTracking, checkout, invoke, pull, worktree
from tests.config import write_workflows


class CleanupCommandTest(unittest.TestCase):
    def cleanup(self, tracking, orca, *args):
        return invoke("cleanup", tracking, orca, *args)

    def test_lists_a_merged_ticket_worktree_without_removing_it(self):
        orca = FakeOrcaCli(checkout() + [worktree("/checkouts/project-wt/live", "task/live", "d" * 40)])
        code, out, _ = self.cleanup(FakeTracking(pull()), orca)
        self.assertEqual(code, 0)
        self.assertEqual(out, "would remove /checkouts/project-wt/finish and branch task/cli/finish\n")
        self.assertEqual(orca.verbs(), ["worktree list"])

    def test_act_removes_the_worktree_and_its_branch_and_a_rerun_finds_nothing(self):
        orca = FakeOrcaCli(checkout())
        code, out, _ = self.cleanup(FakeTracking(pull()), orca, "--act")
        self.assertEqual(code, 0)
        self.assertIn("removed /checkouts/project-wt/finish", out)
        self.assertEqual(orca.calls[-1][1:6], ["worktree", "rm", "--worktree", "path:/checkouts/project-wt/finish",
                                               "--delete-branch"])
        self.assertEqual(self.cleanup(FakeTracking(pull()), orca, "--act")[:2], (0, ""))

    def test_a_head_published_on_the_branch_counts_as_proven(self):
        tracking = FakeTracking(pull(sha="c" * 40), heads={"task/cli/finish": HEAD})
        code, out, _ = self.cleanup(tracking, FakeOrcaCli(checkout()))
        self.assertEqual(code, 0)
        self.assertIn("would remove", out)

    def test_an_unpublished_branch_head_is_kept_and_reported(self):
        orca = FakeOrcaCli(checkout())
        code, out, _ = self.cleanup(FakeTracking(pull(sha="c" * 40)), orca, "--act")
        self.assertEqual(code, 1)
        self.assertIn("keep /checkouts/project-wt/finish: head aaaaaaa of task/cli/finish is not on GitHub", out)
        self.assertNotIn("worktree rm", orca.verbs())

    def test_a_refused_removal_keeps_the_worktree_and_reports_why(self):
        orca = FakeOrcaCli(checkout(), refuse_rm="contains modified or untracked files")
        code, out, _ = self.cleanup(FakeTracking(pull()), orca, "--act")
        self.assertEqual(code, 1)
        self.assertIn("contains modified or untracked files", out)

    def test_after_waits_for_the_terminal_to_be_released(self):
        orca = FakeOrcaCli(checkout(), terminal_open=2)
        with patch("fleet.cli.cleanup.sleep"):
            code, _, _ = self.cleanup(FakeTracking(pull()), orca, "--act", "--after", "pane-one")
        self.assertEqual(code, 0)
        self.assertEqual(orca.verbs(), ["terminal show"] * 3 + ["worktree list", "worktree rm"])

    def test_after_takes_a_closed_terminals_kept_record_as_released(self):
        orca = FakeOrcaCli(checkout(), terminal_open=1, closed_record=True)
        with patch("fleet.cli.cleanup.sleep"):
            code, _, _ = self.cleanup(FakeTracking(pull()), orca, "--act", "--after", "pane-one")
        self.assertEqual(code, 0)
        self.assertEqual(orca.verbs(), ["terminal show"] * 2 + ["worktree list", "worktree rm"])

    def test_after_gives_up_and_removes_nothing_while_the_terminal_stays_open(self):
        orca = FakeOrcaCli(checkout(), terminal_open=10**6)
        ticks = iter(range(0, 10**6, 600))
        with patch("fleet.cli.cleanup.sleep"), patch("fleet.cli.cleanup.clock", lambda: next(ticks)):
            code, _, err = self.cleanup(FakeTracking(pull()), orca, "--act", "--after", "pane-one")
        self.assertEqual(code, 1)
        self.assertIn("still open", err)
        self.assertNotIn("worktree rm", orca.verbs())

    def test_stale_tracking_is_refused(self):
        orca = FakeOrcaCli(checkout())
        code, _, err = self.cleanup(lambda request, timeout: io.BytesIO(b'{"data": null, "stale": true}'), orca, "--act")
        self.assertEqual(code, 1)
        self.assertIn("not available from tracking", err)
        self.assertEqual(orca.calls, [])


class OwnedCleanupCommandTest(unittest.TestCase):
    branch = "task/cli/finish"
    path = "/checkouts/project-wt/finish"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        remote = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.database = self.root / "roadmap" / "project.sqlite3"
        self.database.parent.mkdir()
        write_workflows(self.root, "ci.yml")
        (self.root / "fleet.toml").write_text(
            f'repository = "{REPO}"\nboard = 1\nbase_branch = "main"\n'
            'task_ci_workflow = "ci.yml"\nrelease_workflow = "ci.yml"\nstaging_branch = "main"\n'
            'production_branch = "main"\n[hosts.mac]\ncheckout = "."\n', encoding="utf-8")
        self.command("init", "--bare", "-b", "main", at=remote)
        self.command("init", "-b", "main")
        self.command("-c", "user.name=Fleet Tests", "-c", "user.email=fleet@localhost",
                     "commit", "--allow-empty", "-m", "Merged task")
        self.sha = self.command("rev-parse", "HEAD")
        self.command("branch", self.branch)
        self.command("remote", "add", "origin", str(remote))
        self.command("push", "origin", "main", self.branch)
        self.tracking = FakeTracking(pull(sha=self.sha))
        self.orca = FakeOrcaCli([worktree(self.path, self.branch, self.sha)])
        self.enterContext(patch("fleet.cli.cleanup.load_machine", return_value={
            "accounts": {"local_host": "mac"}, "hosts": {},
        }))

    def command(self, *args, at=None):
        code, result = git(at or self.root, *args)
        self.assertEqual(code, 0, result)
        return result

    def register(self, *, leased=False):
        with open_project(self.database, accounts={}) as store:
            store.own_worktree(15, "mac", self.path, self.branch)
            store.record_owned(15, "remote_branch", "", self.branch)
            store.record_owned(15, "terminal", "mac", "pane-one")
            store.record_owned(15, "pr", "", "40")
            if leased:
                coder = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/sol/medium", "normal")
                store.open_lease(15, "coder", repository=REPO, stage="Coding", session=coder)

    def cleanup(self, *args):
        return invoke("cleanup", self.tracking, self.orca, "--project", str(self.root), *args)

    def test_lists_owned_resources_without_removing_them(self):
        self.register()
        code, out, err = self.cleanup()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("would remove terminal pane-one", out)
        self.assertIn(f"would remove worktree {self.path}", out)
        self.assertIn(f"would remove local_branch {self.branch}", out)
        self.assertIn(f"would remove remote_branch {self.branch}", out)
        self.assertEqual(self.orca.verbs(), ["worktree list"])
        with open_project(self.database) as store:
            self.assertEqual(len(store.owned(15)), 5)

    def test_removes_owned_resources_and_acknowledges_them(self):
        self.register()
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertEqual(self.orca.verbs(), ["terminal close", "worktree show", "worktree rm", "worktree list"])
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(self.command("branch", "--list", self.branch), "")
        self.assertEqual(self.command("ls-remote", "origin", f"refs/heads/{self.branch}"), "")
        with open_project(self.database) as store:
            self.assertEqual(store.owned(15), [])
        self.assertEqual(self.cleanup("--act")[:2], (0, ""))

    def test_keeps_a_ticket_with_a_lease_out_of_both_cleanup_paths(self):
        self.register(leased=True)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("wait for its lease to end", out)
        self.assertEqual(self.orca.verbs(), ["worktree list"])
        self.assertEqual(self.command("branch", "--list", self.branch).strip(), self.branch)

    def test_falls_back_for_a_legacy_pull_when_another_ticket_has_owned_rows(self):
        with open_project(self.database) as store:
            store.own_worktree(16, "mac", "/checkouts/project-wt/other", "task/other")
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"removed {self.path} and branch {self.branch}", out)
        self.assertEqual(self.orca.verbs(), ["worktree list", "worktree rm"])
        with open_project(self.database) as store:
            self.assertEqual(len(store.owned(16)), 2)

    def with_test_host(self):
        config = self.root / "fleet.toml"
        config.write_text(config.read_text() + '[hosts.wsl]\ncheckout = "app"\n', encoding="utf-8")
        self.enterContext(patch("fleet.cli.cleanup.load_machine", return_value={
            "accounts": {"local_host": "mac"}, "hosts": {"wsl": {"environment": "Runner"}},
        }))

    def test_lists_finished_worktrees_beside_a_test_host(self):
        self.with_test_host()
        self.register()
        code, out, err = self.cleanup()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"would remove worktree {self.path}", out)

    def test_act_never_touches_the_test_host(self):
        self.with_test_host()
        self.register()
        with open_project(self.database) as store:
            store.own_worktree(15, "wsl", "/runner/finish", self.branch)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertIn("keep worktree /runner/finish: host wsl is unavailable", out)
        self.assertFalse([argv for argv in self.orca.calls if "Runner" in argv or "path:/runner/finish" in argv])

    def abandon(self, *, state="closed", head=None, at=None):
        self.tracking = FakeTracking(state=state)
        self.tracking.lease = False
        self.path = str(Path(self.enterContext(tempfile.TemporaryDirectory())) / "checkout")
        self.command("worktree", "add", "--detach", self.path, at or self.sha)
        self.orca = FakeOrcaCli([worktree(self.path, self.branch, at or self.sha)])
        with open_project(self.database, accounts={}) as store:
            store.own_worktree(15, "mac", self.path, self.branch, head or self.sha)

    def test_removes_the_untouched_worktree_of_a_ticket_closed_without_a_merge(self):
        self.abandon()
        code, out, err = self.cleanup()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"would remove worktree {self.path}", out)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertEqual(self.orca.worktrees, [])
        self.assertEqual(self.command("branch", "--list", self.branch), "")
        self.assertIn(self.sha, self.command("ls-remote", "origin", f"refs/heads/{self.branch}"))
        self.assertEqual(self.cleanup("--act")[:2], (0, ""))

    def test_keeps_unpublished_commits_of_a_ticket_closed_without_a_merge(self):
        self.abandon(head="c" * 40)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep worktree {self.path}", out)
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_leaves_the_worktree_of_an_open_ticket(self):
        self.abandon(state="open")
        self.assertEqual(self.cleanup("--act"), (0, "", ""))
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_a_branch_that_an_open_ticket_also_owns(self):
        self.abandon()
        self.tracking.states[16] = "open"
        with open_project(self.database) as store:
            store.own_worktree(16, "mac", self.path, self.branch, self.sha)
        self.assertEqual(self.cleanup("--act"), (0, "", ""))
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_every_unmerged_closure_lists_the_unlanded_count_and_preserves_even_a_published_head(self):
        self.abandon()
        self.command("switch", self.branch)
        for _ in range(2):
            self.command("-c", "user.name=Fleet Tests", "-c", "user.email=fleet@localhost",
                         "commit", "--allow-empty", "-m", "Unlanded")
        head = self.command("rev-parse", "HEAD")
        self.command("switch", "main")
        self.tracking.heads[self.branch] = head
        self.orca = FakeOrcaCli([worktree(self.path, self.branch, head)])
        for reason in ("not_planned", "completed", None):
            ticket = {"state": "closed", "state_reason": reason}
            for args in ((), ("--act",)):
                with self.subTest(reason=reason, args=args), patch("fleet.cli.cleanup.decision_issue", return_value=ticket):
                    code, out, err = self.cleanup(*args)
                    self.assertEqual((code, err), (0, ""))
                    self.assertIn(f"#15 {self.branch}: unlanded (2 commits)", out)
                    self.assertNotIn("would remove", out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual(self.command("rev-parse", self.branch), head)

    def commit(self):
        self.command("-c", "user.name=Fleet Tests", "-c", "user.email=fleet@localhost",
                     "commit", "--allow-empty", "-m", "Task")
        return self.command("rev-parse", "HEAD")

    def test_keeps_a_published_commit_that_only_the_local_base_contains(self):
        head = self.commit()
        self.command("branch", "-f", self.branch, head)
        self.command("push", "origin", self.branch)
        self.abandon(head=head)
        self.tracking.heads[self.branch] = head
        self.orca = FakeOrcaCli([worktree(self.path, self.branch, head)])
        for args in ((), ("--act",)):
            code, out, err = self.cleanup(*args)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(out, f"#15 {self.branch}: unlanded (1 commit)\n")
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual(self.command("rev-parse", self.branch), head)

    def test_removes_a_head_on_the_origin_base_while_the_local_base_lags(self):
        head = self.commit()
        self.command("push", "origin", "main")
        self.command("branch", "-f", self.branch, head)
        self.command("reset", "--hard", self.sha)
        self.abandon(head=head, at=head)
        code, out, err = self.cleanup()
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"would remove worktree {self.path}", out)
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"removed worktree {self.path}", out)
        self.assertIn(f"removed local_branch {self.branch}", out)
        self.assertEqual(self.command("branch", "--list", self.branch), "")

    def test_keeps_resources_when_the_origin_base_cannot_be_read(self):
        self.command("update-ref", "-d", "refs/remotes/origin/main")
        self.abandon()
        for args in ((), ("--act",)):
            code, out, err = self.cleanup(*args)
            self.assertEqual((code, err), (1, ""))
            self.assertIn(f"keep worktree {self.branch}: cannot count commits outside origin/main", out)
            self.assertNotIn("remove", out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertEqual(self.command("rev-parse", self.branch), self.sha)

    def assert_all_kept(self, reason):
        with open_project(self.database) as store:
            store.record_owned(15, "terminal", "mac", "pane-one")
            before = store.owned(15)
        for args in ((), ("--act",)):
            code, out, err = self.cleanup(*args)
            self.assertEqual((code, err), (1, ""))
            self.assertEqual(out, f"{reason}\n")
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())
        with open_project(self.database) as store:
            self.assertEqual(store.owned(15), before)

    def test_keeps_every_resource_of_a_ticket_whose_worktree_has_an_untracked_file(self):
        self.abandon()
        (Path(self.path) / "notes.txt").write_text("draft", encoding="utf-8")
        self.assert_all_kept(f"keep worktree {self.path}: it has local changes")

    def test_keeps_every_resource_of_a_ticket_whose_worktree_has_a_staged_file(self):
        self.abandon()
        (Path(self.path) / "notes.txt").write_text("draft", encoding="utf-8")
        self.command("add", "notes.txt", at=self.path)
        self.assert_all_kept(f"keep worktree {self.path}: it has local changes")

    def test_keeps_every_resource_of_a_ticket_whose_worktree_has_an_unstaged_change(self):
        self.abandon()
        notes = Path(self.path) / "notes.txt"
        notes.write_text("draft", encoding="utf-8")
        self.command("add", "notes.txt", at=self.path)
        self.command("-c", "user.name=Fleet Tests", "-c", "user.email=fleet@localhost", "commit", "-m", "Notes", at=self.path)
        notes.write_text("a longer draft", encoding="utf-8")
        self.assert_all_kept(f"keep worktree {self.path}: it has local changes")

    def test_keeps_every_resource_when_a_worktree_status_is_unavailable(self):
        self.abandon()
        with patch("fleet.finish.owned.STATUS", ("status", "--no-such-option")):
            for args in ((), ("--act",)):
                code, out, err = self.cleanup(*args)
                self.assertEqual((code, err), (1, ""))
                self.assertIn(f"keep worktree {self.path}: cannot read local changes", out)
        self.assertNotIn("worktree rm", self.orca.verbs())
        with open_project(self.database) as store:
            self.assertEqual(len(store.owned(15)), 2)

    def test_closes_the_terminal_and_removes_the_clean_worktree_of_a_closed_ticket(self):
        self.abandon()
        with open_project(self.database) as store:
            store.record_owned(15, "terminal", "mac", "pane-one")
        code, out, err = self.cleanup()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("would remove terminal pane-one", out)
        self.assertNotIn("terminal close", self.orca.verbs())
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        self.assertLess(self.orca.verbs().index("terminal close"), self.orca.verbs().index("worktree rm"))
        with open_project(self.database) as store:
            self.assertEqual(store.owned(15), [])

    def test_keeps_every_resource_when_another_open_ticket_names_the_branch(self):
        self.abandon()
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        self.assert_all_kept("keep owned resources for #15: #16 claims its branch or checkout and is open or has a live lease")

    def test_keeps_every_resource_when_the_issue_list_predates_a_conflicting_claim(self):
        self.abandon()
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        before = {"age_seconds": 20, "data": [{"number": 15, "state": "closed"}]}
        self.tracking.snapshots = [before, {}, before]
        with patch("fleet.cli.cleanup.sleep") as sleep:
            self.assert_all_kept("keep owned resources for #15: #16 claims its branch or checkout and is open or has a live lease")
        self.assertEqual(sleep.call_count, 2)

    def test_keeps_every_resource_of_a_checkout_orca_no_longer_lists(self):
        self.abandon()
        (Path(self.path) / "notes.txt").write_text("draft", encoding="utf-8")
        self.orca.worktrees = []
        self.assert_all_kept(f"keep worktree {self.path}: it still exists but Orca no longer lists it")

    def test_clears_the_rows_of_a_checkout_that_is_gone(self):
        self.abandon()
        self.orca.worktrees = []
        with patch("fleet.finish.owned.os") as system:
            system.lstat.side_effect = FileNotFoundError
            code, _, err = self.cleanup("--act")
        self.assertEqual((code, err), (0, ""))
        with open_project(self.database) as store:
            self.assertEqual(store.owned(15), [])
