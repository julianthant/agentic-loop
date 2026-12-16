import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.cli.cleanup import TrackingError, decision_issue
from fleet.github.checkout import git
from fleet.store import LeaseSession, open_project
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
        self.assertNotIn("worktree rm", self.orca.verbs())
        self.assertNotIn("terminal close", self.orca.verbs())

    def assert_ignored(self):
        self.assertEqual(self.cleanup("--act"), (0, "", ""))
        self.assertEqual(self.orca.verbs(), ["worktree list"])

    def test_removes_a_clean_worktree_behind_the_base_and_leaves_its_terminals_to_orca(self):
        self.assertEqual(self.cleanup(), (0, f"would remove {self.path} and branch {self.branch}\n", ""))
        self.assertEqual(self.orca.verbs(), ["worktree list", "worktree show", "worktree show"])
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
        self.assert_kept(f"cannot confirm it is on {self.branch}")

    def test_keeps_local_changes(self):
        (self.path / "notes.txt").write_text("draft", encoding="utf-8")
        self.assert_kept("local changes")

    def test_keeps_a_worktree_git_cannot_read(self):
        (self.path / ".git").write_text("gitdir: /missing\n", encoding="utf-8")
        self.assert_kept("cannot confirm it is on")

    def test_reports_a_removal_orca_refuses(self):
        self.listed(refuse_rm="a terminal is still running")
        code, out, _ = self.cleanup("--act")
        self.assertEqual(code, 1)
        self.assertIn(f"keep {self.path}: ", out)
        self.assertIn("a terminal is still running", out)

    def test_leaves_the_worktree_of_an_open_ticket(self):
        self.tracking.states[15] = "open"
        self.assert_ignored()

    def test_keeps_the_worktree_of_a_ticket_with_a_live_lease(self):
        self.tracking.lease = True
        self.assert_kept("#15 is open or has a live lease")

    def test_keeps_the_worktree_of_a_ticket_with_a_lease_only_in_the_project_store(self):
        with self.store() as store:
            coder = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/sol/medium", "normal")
            store.open_lease(15, "coder", repository=REPO, stage="Coding", session=coder)
        self.assert_kept("#15 is open or has a live lease")

    def test_leaves_a_worktree_whose_title_matches_two_tickets(self):
        self.tracking.states[16] = "open"
        self.tracking.titles[16] = "dashboard / ux-audit: audit it again"
        self.assert_ignored()

    def test_leaves_the_branch_of_an_open_pull_request(self):
        request = pull(merged=False)
        self.tracking.pull = request | {"state": "open", "head": request["head"] | {"ref": self.branch}}
        self.assert_ignored()

    def store(self):
        (self.root / "roadmap").mkdir(exist_ok=True)
        return open_project(self.root / "roadmap" / "project.sqlite3", accounts={})

    def test_leaves_a_branch_the_ledger_records_for_an_open_ticket(self):
        self.tracking.states[16] = "open"
        with self.store() as store:
            store.own_worktree(16, "mac", "/elsewhere", self.branch)
        self.assert_ignored()

    def test_leaves_a_path_the_ledger_records_on_another_branch_of_an_open_ticket(self):
        self.tracking.states[16] = "open"
        with self.store() as store:
            store.own_worktree(16, "mac", str(self.path), "task/dashboard/open-work")
        self.assert_ignored()

    def test_leaves_a_branch_whose_only_ledger_row_is_an_open_tickets_remote_branch(self):
        self.tracking.states[16] = "open"
        with self.store() as store:
            store.record_owned(16, "remote_branch", "", self.branch)
        self.assert_ignored()

    def test_keeps_a_worktree_whose_remote_branch_is_recorded_after_discovery(self):
        def claim(path):
            with self.store() as store:
                store.record_owned(17, "remote_branch", "", "task/16")

        self.assert_change_keeps_second_worktree(claim)

    def test_leaves_a_feasibility_branch_with_the_same_suffix_as_a_closed_ticket(self):
        for branch in ("feasibility/dashboard/ux-audit", "feasibility/15"):
            with self.subTest(branch=branch):
                self.command("switch", "-c", branch, at=self.path)
                self.listed(branch)
                self.assert_ignored()

    def test_removes_only_the_branch_the_fresh_ticket_names(self):
        ticket = {"state": "closed", "leases": []}
        for line in ("Branch: `task/dashboard/other`", "branch: feasibility/dashboard/ux-audit"):
            with self.subTest(line=line), patch("fleet.cli.cleanup.decision_issue",
                                                return_value=ticket | {"body": f"Outcome: audit\n{line}\n"}):
                self.assert_kept("#15 names another branch")
        body = f"Outcome: audit\nBranch: `{self.branch}`\n"
        with patch("fleet.cli.cleanup.decision_issue", return_value=ticket | {"body": body}):
            self.assertEqual(self.cleanup("--act"), (0, f"removed {self.path} and branch {self.branch}\n", ""))

    def test_keeps_a_branch_another_open_or_leased_ticket_names(self):
        for branch in (self.branch, "task/15"):
            if branch != self.branch:
                self.command("branch", "-m", branch, at=self.path)
                self.listed(branch)
            for state, leases in (("open", []), ("closed", [{"role": "coder"}])):
                with self.subTest(branch=branch, state=state):
                    self.tracking.states[16] = state
                    self.tracking.rows = {16: {"title": "dashboard / save: keep edits", "leases": leases,
                                               "body": f"Outcome: save\nBranch: `{branch}`\n"}}
                    self.assert_kept(f"#16 names {branch} and is open or has a live lease")

    def test_keeps_a_worktree_whose_branch_another_open_ticket_names_after_discovery(self):
        def claim(path):
            self.tracking.states[17] = "open"
            self.tracking.rows = {17: {"title": "dashboard / save: keep edits", "body": "Branch: `task/16`"}}

        self.assert_change_keeps_second_worktree(claim)

    def test_waits_for_an_issue_list_read_after_discovery_before_trusting_the_owner(self):
        self.tracking.states[16] = "open"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        for old in ({"age_seconds": 20}, {"duration_seconds": 5}):
            for args in ((), ("--act",)):
                with self.subTest(old=old, args=args), patch("fleet.cli.cleanup.sleep") as sleep:
                    self.tracking.snapshots = [old | {"data": [{"number": 15, "state": "closed"}]}]
                    code, out, err = self.cleanup(*args)
                    self.assertEqual((code, err), (1, ""))
                    self.assertIn(f"keep {self.path}: #16 names {self.branch}", out)
                    sleep.assert_called_once()
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_a_worktree_when_no_issue_list_is_read_after_discovery(self):
        now = [0]
        self.tracking.snapshots = [{"age_seconds": 1000}] * 200
        with (patch("fleet.cli.cleanup.clock", lambda: now[0]),
              patch("fleet.cli.cleanup.sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))):
            self.assert_kept("tracking has no issue list read since this check")

    def test_keeps_a_branch_named_by_a_leased_ticket_the_issue_list_omits(self):
        self.tracking.other_leases = [{"issue": 17, "role": "coder"}]

        def read(tracking, repo, number):
            if number == 17:
                return {"number": 17, "state": "closed", "body": f"Branch: `{self.branch}`"}
            return decision_issue(tracking, repo, number)

        with patch("fleet.cli.cleanup.decision_issue", side_effect=read):
            self.assert_kept(f"#17 names {self.branch} and is open or has a live lease")

    def test_checks_the_worktree_again_after_the_owner_check(self):
        def find(*args):
            (self.path / "notes.txt").write_text("draft", encoding="utf-8")

        for ledger in (False, True):
            with self.subTest(ledger=ledger):
                (self.path / "notes.txt").unlink(missing_ok=True)
                if ledger:
                    with self.store() as store:
                        store.own_worktree(15, "mac", str(self.path), self.branch)
                        store.record_owned(15, "terminal", "mac", "pane-one")
                with patch("fleet.cli.cleanup.other_owner", side_effect=find) as owner:
                    code, out, err = self.cleanup("--act")
                owner.assert_called_once()
                self.assertEqual((code, err), (1, ""))
                self.assertIn("it has local changes", out)
        self.assertNotIn("terminal close", self.orca.verbs())
        self.assertNotIn("worktree rm", self.orca.verbs())

    def test_removes_a_branch_that_only_another_closed_ticket_names(self):
        self.tracking.states[16] = "closed"
        self.tracking.rows = {16: {"body": f"Branch: `{self.branch}`"}}
        self.assertEqual(self.cleanup("--act"), (0, f"removed {self.path} and branch {self.branch}\n", ""))

    def test_keeps_a_worktree_while_the_open_tickets_cannot_be_read(self):
        with patch("fleet.cli.cleanup.other_owner", side_effect=TrackingError("issues are not available from tracking yet")):
            self.assert_kept("issues are not available from tracking yet")

    def assert_change_keeps_second_worktree(self, change):
        other = self.path.parent / "other"
        self.command("worktree", "add", "-b", "task/16", str(other), "main")
        self.tracking.states[16] = "closed"
        self.orca.worktrees.append(worktree(str(other), "task/16"))
        reads = []

        def read(tracking, repo, number):
            issue = decision_issue(tracking, repo, number)
            reads.append(number)
            if number == 16:
                change(other)
            return issue

        with patch("fleet.cli.cleanup.decision_issue", side_effect=read):
            code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(sorted(set(reads)), [15, 16])
        self.assertIn(f"removed {self.path} and branch {self.branch}", out)
        self.assertIn(f"keep {other}: ", out)
        removed = [argv[4] for argv in self.orca.calls if argv[1:3] == ["worktree", "rm"]]
        self.assertEqual(removed, [f"path:{self.path}"])

    def test_keeps_a_worktree_that_gains_a_commit_after_discovery(self):
        self.assert_change_keeps_second_worktree(lambda path: self.commit("Unique", at=path))

    def test_keeps_a_worktree_that_switches_branch_after_discovery(self):
        self.assert_change_keeps_second_worktree(lambda path: self.command("switch", "-c", "task/17", at=path))

    def test_keeps_a_worktree_orca_lists_on_another_branch_or_project_after_discovery(self):
        for field, value in (("branch", "refs/heads/task/17"), ("projectId", "github:team/other"),
                             ("isMainWorktree", True)):
            with self.subTest(field=field):
                self.listed()

                def change(tracking, repo, number, field=field, value=value):
                    issue = decision_issue(tracking, repo, number)
                    self.orca.worktrees[1][field] = value
                    return issue

                with patch("fleet.cli.cleanup.decision_issue", side_effect=change):
                    code, out, _ = self.cleanup("--act")
                self.assertEqual(code, 1)
                self.assertIn("Orca no longer lists it", out)
                self.assertNotIn("worktree rm", self.orca.verbs())

    def test_keeps_a_worktree_the_ledger_records_after_discovery(self):
        def claim(path):
            with self.store() as store:
                store.own_worktree(17, "mac", str(path), "task/17")

        self.assert_change_keeps_second_worktree(claim)

    def test_keeps_a_worktree_whose_ticket_is_leased_after_discovery(self):
        def lease(path):
            with self.store() as store:
                coder = LeaseSession("ctx_one", "pane-one", "mac", "", "codex/sol/medium", "normal")
                store.open_lease(16, "coder", repository=REPO, stage="Coding", session=coder)

        self.assert_change_keeps_second_worktree(lease)

    def test_keeps_a_worktree_whose_branch_gets_an_open_pull_request_after_discovery(self):
        def propose(path):
            request = pull(merged=False)
            self.tracking.pull = request | {"state": "open", "head": request["head"] | {"ref": "task/16"}}

        self.assert_change_keeps_second_worktree(propose)

    def test_keeps_a_ticket_reopened_since_the_lookup(self):
        with patch("fleet.cli.cleanup.decision_issue", return_value={"state": "open", "leases": []}):
            self.assert_kept("#15 is open or has a live lease")

    def test_one_failed_ticket_read_keeps_only_its_worktree(self):
        other = self.path.parent / "other"
        self.command("worktree", "add", "-b", "task/15", str(other), "main")
        self.orca.worktrees.append(worktree(str(other), "task/15"))
        self.tracking.fail_lookup = "dashboard / ux-audit:"
        code, out, err = self.cleanup("--act")
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"keep {self.path}: tracking API unavailable", out)
        self.assertIn(f"removed {other} and branch task/15", out)
